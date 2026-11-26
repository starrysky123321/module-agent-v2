"""Qwen adapter for bounded, unverified paper implementation generation."""

import ast
import json
import re

from openai import AsyncOpenAI

from module_agent.code.domain.artifact import (
    GeneratedImplementation,
    RepairedImplementation,
    ReproductionPlan,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.shared.llm.usage import capture_completion_usage
from module_agent.shared.llm.call import observed_model_call, validate_model_timeout


SYSTEM_PROMPT = """
You produce a small, reviewable Python candidate implementation of a computer
science paper method. Use only the supplied paper metadata, method profile, and
reproduction plan. Do not claim scientific equivalence or successful execution.

Return:
- algorithm_py: one self-contained Python module exposing run(inputs: dict) -> dict
- test_algorithm_py: deterministic pytest tests for the public behavior
- dependencies: only required PyPI package specifiers
- warnings: every assumption or missing paper detail that affects fidelity

Constraints:
- Write warnings, comments and explanatory docstrings in Simplified Chinese.
  Preserve Python syntax, API identifiers and dependency specifiers unchanged.
- no network, subprocess, shell, dynamic eval/exec, filesystem deletion, or secrets
- no downloading datasets or weights
- keep the implementation deterministic and CPU-compatible by default
- represent underspecified paper operations with explicit, documented assumptions
""".strip()

REPAIR_SYSTEM_PROMPT = """
You repair a small, reviewable Python candidate implementation of a computer
science paper method using structured sandbox validation failure feedback.
Do not claim scientific equivalence or successful execution.

Return:
- algorithm_py: fixed self-contained Python module exposing run(inputs: dict) -> dict
- dependencies: only required PyPI package specifiers
- warnings: concise Chinese notes on fixes applied and remaining assumptions

Constraints:
- The acceptance tests in read_only_test_algorithm_py are frozen and read-only.
  Use them as context to fix the root cause in failure_feedback by changing only
  the algorithm and its dependencies. Do not modify, replace, or bypass the tests.
- Write warnings, comments and explanatory docstrings in Simplified Chinese.
  Preserve Python syntax, API identifiers and dependency specifiers unchanged.
- no network, subprocess, shell, dynamic eval/exec, filesystem deletion, or secrets
- no downloading datasets or weights
- keep the implementation deterministic and CPU-compatible by default
""".strip()

_DEPENDENCY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:[<>=!~]=?[^\s]+)?$")


class QwenReproductionCodeGenerator:
    """Generate source as data; execution happens only in Validation sandbox."""

    def __init__(
        self, client: AsyncOpenAI, model: str, *, timeout_seconds: float = 180.0
    ) -> None:
        self.client = client
        self.model = model.strip()
        if not self.model:
            raise ValueError("model 不能为空")
        validate_model_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    async def generate(
        self,
        paper: CodePaperInput,
        plan: ReproductionPlan,
        *,
        code_requirements: str | None = None,
    ) -> GeneratedImplementation:
        payload = {
            "paper": paper.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
            "code_requirements": code_requirements,
        }
        async with observed_model_call(
            stage="reproduction_implementation",
            model=self.model,
            timeout_seconds=self.timeout_seconds,
        ) as call:
            completion = await self.client.chat.completions.parse(
                model=self.model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                response_format=GeneratedImplementation,
            )
            if getattr(completion, "usage", None) is not None:
                call.usage = capture_completion_usage(completion)
            result = completion.choices[0].message.parsed
            if result is None:
                raise ValueError("Qwen returned no parsed implementation")
            invalid = [
                dependency
                for dependency in result.dependencies
                if not _DEPENDENCY.fullmatch(dependency)
            ]
            if invalid:
                raise ValueError("Generated dependencies contain invalid specs")
            self._validate_source(result.algorithm_py, "algorithm_py")
            self._validate_source(result.test_algorithm_py, "test_algorithm_py")
        return result

    async def repair(
        self,
        paper: CodePaperInput,
        plan: ReproductionPlan,
        *,
        current_algorithm_py: str,
        current_test_algorithm_py: str,
        current_dependencies: list[str],
        failure_feedback: str,
        code_requirements: str | None = None,
    ) -> RepairedImplementation:
        """Generate a patched candidate implementation from sandbox errors."""
        payload = {
            "paper": paper.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
            "code_requirements": code_requirements,
            "current_implementation": {
                "algorithm_py": current_algorithm_py,
                "dependencies": current_dependencies,
            },
            "read_only_test_algorithm_py": current_test_algorithm_py,
            "failure_feedback": failure_feedback,
        }
        async with observed_model_call(
            stage="reproduction_repair",
            model=self.model,
            timeout_seconds=self.timeout_seconds,
        ) as call:
            completion = await self.client.chat.completions.parse(
                model=self.model,
                messages=[
                    {"role": "system", "content": REPAIR_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                response_format=RepairedImplementation,
            )
            if getattr(completion, "usage", None) is not None:
                call.usage = capture_completion_usage(completion)
            result = completion.choices[0].message.parsed
            if result is None:
                raise ValueError("Qwen returned no parsed repair implementation")
            invalid = [
                dependency
                for dependency in result.dependencies
                if not _DEPENDENCY.fullmatch(dependency)
            ]
            if invalid:
                raise ValueError("Repaired dependencies contain invalid specs")
            self._validate_source(result.algorithm_py, "algorithm_py")
        return result

    @staticmethod
    def _validate_source(source: str, field: str) -> None:
        """Reject syntax errors and obvious host/network execution primitives."""
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            raise ValueError(f"Generated {field} is not valid Python") from exc
        forbidden_modules = {"httpx", "requests", "socket", "subprocess", "urllib"}
        forbidden_calls = {"eval", "exec", "compile", "__import__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(
                    alias.name.split(".", 1)[0] in forbidden_modules
                    for alias in node.names
                ):
                    raise ValueError(f"Generated {field} imports unsafe modules")
            elif isinstance(node, ast.ImportFrom):
                if (node.module or "").split(".", 1)[0] in forbidden_modules:
                    raise ValueError(f"Generated {field} imports unsafe modules")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in forbidden_calls
            ):
                raise ValueError(f"Generated {field} uses unsafe builtins")
