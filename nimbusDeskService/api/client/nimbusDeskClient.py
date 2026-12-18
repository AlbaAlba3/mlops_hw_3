from urllib.parse import quote

import httpx


class NimbusDeskClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
    ):
        request_headers = {
            "Authorization": f"Bearer {self.token}",
        }

        response = httpx.request(
            method=method,
            url=f"{self.base_url}{path}",
            headers=request_headers,
            json=json,
            timeout=10,
            trust_env=False,
        )

        response.raise_for_status()
        return response.json()

    def get_identity(self):
        return self._request("GET", "/identity")

    def get_account(self):
        return self._request(
            "GET",
            "/account",
        )

    def get_service_status(self, service_id: str):
        service_id = quote(service_id, safe="")

        return self._request(
            "GET",
            f"/services/{service_id}/status",
        )

    def get_ticket(self, ticket_id: str):
        ticket_id = quote(ticket_id, safe="")

        return self._request(
            "GET",
            f"/tickets/{ticket_id}",
        )

    def propose_ticket(self, proposal: dict):
        return self._request("POST", "/ticket-proposals", json=proposal)

    def replace_ticket(self, proposal_id: str, proposal: dict):
        return self._request("PATCH", f"/ticket-proposals/{quote(proposal_id, safe='')}", json=proposal)

    def confirm_ticket(self, proposal_id: str):
        return self._request("POST", f"/ticket-proposals/{quote(proposal_id, safe='')}/confirm")
