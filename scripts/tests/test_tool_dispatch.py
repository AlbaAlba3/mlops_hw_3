import unittest
from unittest.mock import Mock

from nimbusDeskService.instruments.dispatcher import dispatch_tool


class ToolDispatchTest(unittest.TestCase):
    def test_unknown_tool_and_model_injected_identity_are_rejected(self):
        client = Mock()
        unknown = dispatch_tool("create_ticket", "{}", client=client)
        invalid = dispatch_tool("get_account", '{"tenant_id":"foreign"}', client=client)
        self.assertEqual(unknown["error"]["code"], "unknown_tool")
        self.assertEqual(invalid["error"]["code"], "invalid_arguments")
        self.assertEqual(client.mock_calls, [])

    def test_repeat_with_normalized_arguments_is_blocked(self):
        client = Mock()
        client.get_service_status.return_value = {
            "service_id": "upload", "region": "eu", "status": "ok",
            "incident_id": None, "description": "Available",
        }
        seen = set()
        first = dispatch_tool("get_service_status", '{"service_id":" upload "}', client=client, seen=seen)
        repeated = dispatch_tool("get_service_status", '{"service_id": "upload"}', client=client, seen=seen)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(repeated["error"]["code"], "duplicate_call")
        client.get_service_status.assert_called_once_with("upload")
        client.get_account.assert_not_called()

    def test_status_uses_region_and_incident_from_api(self):
        from nimbusDeskService.agent.engine import stream_agent_events

        client = Mock()
        client.get_account.return_value = {
            "tenant_id": "test", "name": "Test", "plan": "Team", "region": "us",
            "storage_used_gib": 0, "storage_limit_gib": 1,
        }
        client.get_service_status.return_value = {
            "service_id": "auth", "region": "us", "status": "outage",
            "incident_id": "INC-23", "description": "Сервис входа недоступен",
        }
        chunks = list(stream_agent_events(
            "Сейчас вход в нашей организации вообще работает?",
            model_url="", model_name="", domain_client=client,
        ))
        self.assertIn("INC-23", chunks[0][1]["text"])
        self.assertIn("недоступен", chunks[0][1]["text"])
        client.get_service_status.assert_called_once_with("auth")
        client.get_account.assert_called_once()

    def test_status_failure_does_not_invent_an_answer(self):
        import httpx

        from nimbusDeskService.agent.engine import stream_agent_events

        client = Mock()
        client.get_account.return_value = {
            "tenant_id": "test", "name": "Test", "plan": "Team", "region": "eu",
            "storage_used_gib": 0, "storage_limit_gib": 1,
        }
        client.get_service_status.side_effect = httpx.ReadTimeout("timeout")
        chunks = list(stream_agent_events(
            "Каков текущий статус загрузок для моей организации?",
            model_url="", model_name="", domain_client=client,
        ))
        self.assertIn("проверить не удалось", chunks[0][1]["text"])
        client.get_service_status.assert_called_once_with("upload")
