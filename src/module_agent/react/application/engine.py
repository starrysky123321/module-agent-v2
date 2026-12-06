import json
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from uuid import uuid4
from module_agent.memory.domain.working_memory import WorkingMemory, ReactStepRecord
from module_agent.memory.application.service import MemoryService
from module_agent.react.domain.tools import ToolRegistry
from module_agent.react.domain.trace import ReactDecision, ReactPlanner, ReactRunTrace, ReactTraceRepository
from module_agent.react.adapters.tools import PinFactTool


class JsonLlmReactPlanner:
    def __init__(self, completion: Callable[[str], Awaitable[str]]): self.completion = completion
    async def decide(self, prompt_context: str, tool_schemas: list[dict[str, Any]], step: int, max_steps: int) -> ReactDecision:
        prompt = (f'You are a reproduction agent. Choose one action. Return only a JSON object with thought, action (tool, finish, abort), tool_name, tool_args, final_summary, root_cause, fix_strategy. Finish only after successful verification.\nStep {step}/{max_steps}\nTools: {json.dumps(tool_schemas)}\n{prompt_context}')
        try:
            raw = await self.completion(prompt)
            return ReactDecision.model_validate_json(raw)
        except (ValueError, TypeError) as exc:
            return ReactDecision(thought=f'Invalid planner response: {exc}', action='tool', tool_name='__invalid_planner_response__')


class ReactAgentEngine:
    def __init__(self, planner: ReactPlanner, tool_registry: ToolRegistry, memory_service: MemoryService, trace_repository: ReactTraceRepository, *, max_steps: int = 20, max_token_budget: int = 6000, keep_recent_steps: int = 4):
        if max_steps < 1: raise ValueError('max_steps must be positive')
        self.planner, self.registry, self.memory_service, self.repository = planner, tool_registry, memory_service, trace_repository
        self.max_steps, self.max_token_budget, self.keep_recent_steps = max_steps, max_token_budget, keep_recent_steps
        self.working_memory: WorkingMemory | None = None

    async def run(self, *, paper_title: str, workspace_path: str, objective: str, error_signature: str = '', error_category: str = 'unknown', repo_url: str | None = None, trace_id: str | None = None) -> ReactRunTrace:
        memory = WorkingMemory(objective=objective, max_token_budget=self.max_token_budget, keep_recent_steps=self.keep_recent_steps)
        self.working_memory = memory
        # A per-run registry ensures pinned facts always target this run.
        registry = ToolRegistry([t for t in self.registry._tools.values() if t.name != 'pin_fact'] + [PinFactTool(memory)])
        existing = await self.repository.get(trace_id) if trace_id else None
        created = existing.created_at if existing else datetime.now(timezone.utc)
        trace_id = trace_id or str(uuid4())
        status, summary, episode_id, verified = 'BUDGET_EXHAUSTED', None, None, False
        recent: list[tuple[str, str]] = []
        steps = 0
        for step in range(1, self.max_steps + 1):
            steps = step
            try:
                decision = await self.planner.decide(memory.render_prompt_context(), registry.schemas(), step, self.max_steps)
                decision = ReactDecision.model_validate(decision)
            except Exception as exc:
                decision = ReactDecision(thought=f'Planner failed: {exc}', action='abort')
            obs, record_status = '', 'ok'
            if decision.action == 'tool':
                name = decision.tool_name or ''
                signature = (name, json.dumps(decision.tool_args, sort_keys=True, separators=(',', ':'), default=str))
                if recent and signature == recent[-1]:
                    obs, record_status = 'Repeated identical tool call blocked. Change strategy before trying again.', 'error'
                else:
                    result = await registry.dispatch(name, decision.tool_args)
                    obs = result.output + (f'\nError: {result.error}' if result.error else '')
                    record_status = 'ok' if result.success else 'error'
                    if name == 'edit_file' and result.success: verified = False
                    if name == 'run_in_sandbox':
                        verified = result.success
                        if not result.success and not error_signature: error_signature = obs[:2000]
                        if result.metadata.get('env_fault'): status, summary = 'ABORTED_ENV_FAULT', obs
                recent.append(signature)
                recent = recent[-5:]
            elif decision.action == 'finish':
                if verified and decision.root_cause and decision.fix_strategy:
                    status, summary, record_status = 'COMPLETED', decision.final_summary, 'final'
                    if decision.root_cause and decision.fix_strategy:
                        episode = await self.memory_service.remember_episode(paper_title=paper_title, repo_url=repo_url, error_signature=error_signature or objective, error_category=error_category, root_cause=decision.root_cause, fix_strategy=decision.fix_strategy, verified=True)
                        episode_id = episode.id
                    obs = summary or 'Verified reproduction completed.'
                else:
                    obs, record_status = 'Cannot finish: successful verification, root cause, and fix strategy are required.', 'error'
            else:
                status, summary, obs, record_status = 'FAILED', decision.final_summary, decision.final_summary or 'Agent aborted.', 'final'
            memory.add_step(ReactStepRecord(step=step, thought=decision.thought, action_name=decision.tool_name or decision.action, action_args=decision.tool_args, observation=obs, status=record_status, token_estimate=(len(obs) + len(decision.thought) + 3)//4))
            progress = ReactRunTrace(trace_id=trace_id, paper_title=paper_title, workspace_path=str(workspace_path), status='RUNNING', steps_taken=steps, max_steps=self.max_steps, working_memory_snapshot=memory.to_checkpoint_dict(), created_at=created)
            try:
                await self.repository.save(progress)
            except Exception:
                logging.getLogger(__name__).exception('Failed to persist ReAct progress')
                session = getattr(self.repository, 'session', None)
                if session is not None:
                    await session.rollback()
            if status != 'BUDGET_EXHAUSTED': break
        trace = ReactRunTrace(trace_id=trace_id, paper_title=paper_title, workspace_path=str(workspace_path), status=status, steps_taken=steps, max_steps=self.max_steps, final_summary=summary, working_memory_snapshot=memory.to_checkpoint_dict(), episode_memory_id=episode_id, created_at=created, finished_at=datetime.now(timezone.utc))
        return await self.repository.save(trace)
