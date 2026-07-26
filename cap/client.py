from __future__ import annotations
import httpx

class CognitiveAgentClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 30):
        self.client=httpx.Client(base_url=base_url.rstrip('/'),headers={'X-API-Key':api_key},timeout=timeout)
    def status(self): return self.client.get('/api/status').raise_for_status().json()
    def create_session(self, environment='sandbox', agent_name='Cognitive Enterprise Agent', initial_state=None):
        return self.client.post('/api/sessions',json={'environment':environment,'agent_name':agent_name,'initial_state':initial_state or {}}).raise_for_status().json()
    def ingest(self, session_id, events): return self.client.post(f'/api/sessions/{session_id}/events',json={'events':events}).raise_for_status().json()
    def invoke(self, session_id, request, approval_token=None):
        headers={'X-Execution-Approval':approval_token} if approval_token else None
        return self.client.post(f'/api/sessions/{session_id}/invoke',json=request,headers=headers).raise_for_status().json()
    def replay(self, trace_id): return self.client.post(f'/api/traces/{trace_id}/replay').raise_for_status().json()
