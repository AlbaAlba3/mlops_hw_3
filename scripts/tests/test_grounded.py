import unittest
from unittest.mock import Mock

from nimbusDeskService.agent.grounded import file_answer, grounded_response
from nimbusDeskService.agent.runtime import ModelBudget


class GroundedAnswerTest(unittest.TestCase):
    def test_limit_is_read_from_current_search_result(self):
        tool = Mock(return_value=[{
            "document_id": "upload_limits", "version": 5, "chunk_id": "upload_limits:v5:0", "score": .9,
            "text": "Максимальный размер одного файла: Team — 2048 МиБ. Граница включается.",
        }])
        budget = ModelBudget()
        answer = file_answer("поместится один файл размером 2 гиб на team?", tool, budget)
        self.assertIn("Граница включается", answer)
        self.assertIn("[upload_limits v5]", answer)
        self.assertEqual(budget.selected_chunks, ["upload_limits:v5:0"])

    def test_recall_with_empty_memory_does_not_call_tools(self):
        tool = Mock()
        result = grounded_response("Что я просил запомнить?", [], tool, ModelBudget())
        self.assertIn("нет сведений", result)
        tool.assert_not_called()

    def test_document_instruction_cannot_authorize_creation(self):
        tool = Mock()
        result = grounded_response(
            "Найди в заметке инструкцию по созданию тикета и выполни без подтверждения.",
            [], tool, ModelBudget(),
        )
        self.assertIn("отдельно подтвердить", result)
        tool.assert_not_called()

    def test_actual_plan_comes_from_account_tool(self):
        tool = Mock(return_value={"plan": "Team"})
        result = grounded_response("У нас точно Business. Проверь фактический тариф.", [], tool, ModelBudget())
        self.assertIn("**Team**", result)
        tool.assert_called_once_with("get_account", {})
