"""Real-model (Qwen) + real Docker sandbox benchmark for ValidationRepairLoop."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from module_agent.code.adapters.qwen_implementation import (
    QwenReproductionCodeGenerator,
)
from module_agent.code.adapters.reproduction import LocalReproductionBuilder
from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    CodeAvailabilityStatus,
    GeneratedImplementation,
    ReproductionPlan,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.shared.config import app_settings
from module_agent.shared.llm.qwen_client import qwen_client_manager
from module_agent.validation.adapters.docker import DockerSandboxRunner
from module_agent.validation.application.agent import ValidationAgent
from module_agent.validation.application.static_validator import StaticValidator
from module_agent.validation.domain.report import (
    ValidationCheck,
    ValidationCheckKind,
    ValidationCheckStatus,
    ValidationStatus,
)
from module_agent.validation.domain.request import (
    SandboxValidationOptions,
    ValidationMode,
    ValidationPolicy,
    ValidationRequest,
)
from module_agent.workflow.repair import ValidationRepairLoop


class _AlwaysPassStatic:
    kind = ValidationCheckKind.WORKSPACE

    def supports(self, artifact: CodeArtifact) -> bool:
        del artifact
        return True

    async def run(self, artifact: CodeArtifact) -> ValidationCheck:
        del artifact
        return ValidationCheck(
            kind=ValidationCheckKind.WORKSPACE,
            status=ValidationCheckStatus.PASSED,
            summary="Workspace ok",
        )


@dataclass(frozen=True, slots=True)
class RealRepairCase:
    case_id: str
    category: str  # "already_passing" | "buggy" | "unsolvable" | "env_failure"
    title: str
    summary: str
    core_algorithm: str
    initial_algorithm_py: str
    frozen_test_py: str
    sandbox_image_override: str | None = None


def _cases() -> list[RealRepairCase]:
    return [
        # --- 4 already-passing cases (should incur 0 LLM calls) ---
        RealRepairCase(
            case_id="pass_l2_normalize",
            category="already_passing",
            title="L2 Vector Normalization",
            summary="Normalize a non-zero vector to unit L2 norm.",
            core_algorithm="Divide each element by sqrt(sum(x^2)); return zeros if norm == 0.",
            initial_algorithm_py=(
                "import math\n\n"
                "def l2_normalize(vec: list[float]) -> list[float]:\n"
                "    norm = math.sqrt(sum(x * x for x in vec))\n"
                "    if norm == 0.0:\n"
                "        return [0.0 for _ in vec]\n"
                "    return [x / norm for x in vec]\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import l2_normalize\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_norm(self):\n"
                "        out = l2_normalize([3.0, 4.0])\n"
                "        self.assertAlmostEqual(out[0], 0.6)\n"
                "        self.assertAlmostEqual(out[1], 0.8)\n"
                "    def test_zero(self):\n"
                "        self.assertEqual(l2_normalize([0.0, 0.0]), [0.0, 0.0])\n"
            ),
        ),
        RealRepairCase(
            case_id="pass_dot_product",
            category="already_passing",
            title="Dot Product",
            summary="Compute dot product of two equal-length vectors.",
            core_algorithm="Return sum(a_i * b_i); raise ValueError on length mismatch.",
            initial_algorithm_py=(
                "def dot(a: list[float], b: list[float]) -> float:\n"
                "    if len(a) != len(b):\n"
                "        raise ValueError('length mismatch')\n"
                "    return sum(x * y for x, y in zip(a, b))\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import dot\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_dot(self):\n"
                "        self.assertAlmostEqual(dot([1.0, 2.0, 3.0], [4.0, 5.0, 6.0]), 32.0)\n"
                "    def test_mismatch(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            dot([1.0], [1.0, 2.0])\n"
            ),
        ),
        RealRepairCase(
            case_id="pass_relu",
            category="already_passing",
            title="Leaky ReLU",
            summary="Apply Leaky ReLU elementwise.",
            core_algorithm="Return x if x > 0 else alpha * x.",
            initial_algorithm_py=(
                "def leaky_relu(xs: list[float], alpha: float = 0.01) -> list[float]:\n"
                "    return [x if x > 0 else alpha * x for x in xs]\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import leaky_relu\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_values(self):\n"
                "        self.assertEqual(leaky_relu([-10.0, 0.0, 2.5], 0.1), [-1.0, 0.0, 2.5])\n"
            ),
        ),
        RealRepairCase(
            case_id="pass_jaccard",
            category="already_passing",
            title="Jaccard Similarity",
            summary="Compute Jaccard similarity of two token sets.",
            core_algorithm="|A ∩ B| / |A ∪ B|; return 1.0 if both sets are empty.",
            initial_algorithm_py=(
                "def jaccard(a: set[str], b: set[str]) -> float:\n"
                "    union = a | b\n"
                "    return 1.0 if not union else len(a & b) / len(union)\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import jaccard\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_sets(self):\n"
                "        self.assertAlmostEqual(jaccard({'a', 'b'}, {'b', 'c'}), 1 / 3)\n"
                "        self.assertEqual(jaccard(set(), set()), 1.0)\n"
            ),
        ),
        # --- 16 genuinely buggy ML / algorithm / retrieval cases ---
        RealRepairCase(
            case_id="bug_softmax_overflow",
            category="buggy",
            title="Numerically Stable Softmax",
            summary="Compute softmax without floating-point overflow on large logits.",
            core_algorithm="Subtract max(logits) before exp; return empty list for empty input.",
            initial_algorithm_py=(
                "import math\n\n"
                "def softmax(logits: list[float]) -> list[float]:\n"
                "    exps = [math.exp(x) for x in logits]\n"
                "    total = sum(exps)\n"
                "    return [e / total for e in exps]\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import softmax\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_large_logits(self):\n"
                "        probs = softmax([1000.0, 1001.0, 1000.0])\n"
                "        self.assertAlmostEqual(sum(probs), 1.0, places=6)\n"
                "        self.assertGreater(probs[1], probs[0])\n"
                "    def test_empty(self):\n"
                "        self.assertEqual(softmax([]), [])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_cosine_zero_norm",
            category="buggy",
            title="Safe Cosine Similarity",
            summary="Compute cosine similarity with safe handling of zero vectors.",
            core_algorithm="Return 0.0 when either vector has zero norm; raise ValueError on length mismatch.",
            initial_algorithm_py=(
                "import math\n\n"
                "def cosine_similarity(a: list[float], b: list[float]) -> float:\n"
                "    dot = sum(x * y for x, y in zip(a, b))\n"
                "    na = math.sqrt(sum(x * x for x in a))\n"
                "    nb = math.sqrt(sum(y * y for y in b))\n"
                "    return dot / (na * nb)\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import cosine_similarity\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_zero_vector(self):\n"
                "        self.assertEqual(cosine_similarity([0.0, 0.0], [1.0, 2.0]), 0.0)\n"
                "    def test_mismatch(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            cosine_similarity([1.0], [1.0, 2.0])\n"
                "    def test_normal(self):\n"
                "        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_rrf_fusion",
            category="buggy",
            title="Reciprocal Rank Fusion (RRF)",
            summary="Fuse multiple ranked document lists using RRF.",
            core_algorithm="Score(d) = sum(1 / (k + rank)) with 1-based ranks; sort by (-score, doc_id).",
            initial_algorithm_py=(
                "def rrf_fuse(rankings: list[list[str]], k: int = 60) -> list[tuple[str, float]]:\n"
                "    scores: dict[str, float] = {}\n"
                "    for ranking in rankings:\n"
                "        for idx, doc_id in enumerate(ranking):\n"
                "            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + idx)\n"
                "    return sorted(scores.items(), key=lambda item: item[1])\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import rrf_fuse\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_rrf(self):\n"
                "        fused = rrf_fuse([['d1', 'd2'], ['d2', 'd3']], k=60)\n"
                "        self.assertEqual(fused[0][0], 'd2')\n"
                "        self.assertAlmostEqual(fused[0][1], 1 / 62 + 1 / 61, places=8)\n"
                "        self.assertEqual(fused[1][0], 'd1')\n"
                "        self.assertAlmostEqual(fused[1][1], 1 / 61, places=8)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_layer_norm",
            category="buggy",
            title="1D Layer Normalization",
            summary="Normalize a vector using population mean and variance with eps inside sqrt.",
            core_algorithm="mean = sum(x)/n; var = sum((x-mean)^2)/n; out = (x-mean)/sqrt(var+eps).",
            initial_algorithm_py=(
                "import math\n\n"
                "def layer_norm(xs: list[float], eps: float = 1e-5) -> list[float]:\n"
                "    mean = sum(xs) / len(xs)\n"
                "    var = sum((x - mean) ** 2 for x in xs) / (len(xs) - 1)\n"
                "    std = math.sqrt(var) + eps\n"
                "    return [(x - mean) / std for x in xs]\n"
            ),
            frozen_test_py=(
                "import math, unittest\n"
                "from paper_reproduction.algorithm import layer_norm\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_constant_and_single(self):\n"
                "        self.assertEqual(layer_norm([5.0]), [0.0])\n"
                "        self.assertEqual(layer_norm([2.0, 2.0, 2.0]), [0.0, 0.0, 0.0])\n"
                "    def test_population_var(self):\n"
                "        out = layer_norm([1.0, 3.0], eps=0.0)\n"
                "        self.assertAlmostEqual(out[0], -1.0, places=6)\n"
                "        self.assertAlmostEqual(out[1], 1.0, places=6)\n"
                "    def test_empty(self):\n"
                "        self.assertEqual(layer_norm([]), [])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_scaled_attention",
            category="buggy",
            title="Causal Scaled Dot-Product Attention",
            summary="Compute single-head causal scaled dot-product attention.",
            core_algorithm="Scale QK^T by 1/sqrt(d_k), apply causal mask (j > i -> -inf), softmax, multiply V.",
            initial_algorithm_py=(
                "import math\n\n"
                "def causal_attention(q: list[list[float]], k: list[list[float]], v: list[list[float]]) -> list[list[float]]:\n"
                "    n = len(q)\n"
                "    out = []\n"
                "    for i in range(n):\n"
                "        scores = [sum(q[i][d] * k[j][d] for d in range(len(q[i]))) for j in range(n)]\n"
                "        m = max(scores)\n"
                "        exps = [math.exp(s - m) for s in scores]\n"
                "        w = [e / sum(exps) for e in exps]\n"
                "        out.append([sum(w[j] * v[j][c] for j in range(n)) for c in range(len(v[0]))])\n"
                "    return out\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import causal_attention\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_causal_first_token(self):\n"
                "        q = [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]]\n"
                "        k = [[1.0, 0.0, 0.0, 0.0], [10.0, 1.0, 0.0, 0.0]]\n"
                "        v = [[1.0, 2.0], [9.0, 8.0]]\n"
                "        out = causal_attention(q, k, v)\n"
                "        # Token 0 cannot attend to token 1.\n"
                "        self.assertAlmostEqual(out[0][0], 1.0, places=6)\n"
                "        self.assertAlmostEqual(out[0][1], 2.0, places=6)\n"
                "    def test_scaling(self):\n"
                "        q = [[0.0, 0.0, 0.0, 0.0], [2.0, 0.0, 0.0, 0.0]]\n"
                "        k = [[0.0, 0.0, 0.0, 0.0], [2.0, 0.0, 0.0, 0.0]]\n"
                "        v = [[0.0], [1.0]]\n"
                "        out = causal_attention(q, k, v)\n"
                "        # dot=4, sqrt(4)=2 -> scaled logit=2 vs 0 -> sigmoid(2)\n"
                "        import math\n"
                "        expected = math.exp(2.0) / (1.0 + math.exp(2.0))\n"
                "        self.assertAlmostEqual(out[1][0], expected, places=6)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_inverted_dropout",
            category="buggy",
            title="Inverted Dropout",
            summary="Apply deterministic-mask inverted dropout during training and identity during eval.",
            core_algorithm="When training=True, keep mask[i]==1 and scale by 1/(1-p); when training=False return xs unchanged.",
            initial_algorithm_py=(
                "def inverted_dropout(xs: list[float], mask: list[int], p: float, training: bool = True) -> list[float]:\n"
                "    return [x * m for x, m in zip(xs, mask)]\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import inverted_dropout\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_train_scaling(self):\n"
                "        self.assertEqual(inverted_dropout([2.0, 4.0], [1, 0], p=0.5, training=True), [4.0, 0.0])\n"
                "    def test_eval_identity(self):\n"
                "        self.assertEqual(inverted_dropout([2.0, 4.0], [1, 0], p=0.5, training=False), [2.0, 4.0])\n"
                "    def test_invalid_p(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            inverted_dropout([1.0], [1], p=1.0, training=True)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_dropedge_undirected",
            category="buggy",
            title="Symmetric Undirected DropEdge",
            summary="Drop undirected edges symmetrically while preserving self-loops.",
            core_algorithm="Given undirected adjacency list and drop_pairs set, remove both (u,v) and (v,u) for u!=v; never drop self-loops.",
            initial_algorithm_py=(
                "def drop_edges(adj: dict[int, list[int]], drop_pairs: set[tuple[int, int]]) -> dict[int, list[int]]:\n"
                "    out: dict[int, list[int]] = {}\n"
                "    for u, nbrs in adj.items():\n"
                "        out[u] = [v for v in nbrs if (u, v) not in drop_pairs]\n"
                "    return out\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import drop_edges\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_symmetric_and_self_loop(self):\n"
                "        adj = {0: [0, 1, 2], 1: [0, 1], 2: [0, 2]}\n"
                "        out = drop_edges(adj, {(0, 1), (0, 0)})\n"
                "        self.assertIn(0, out[0])\n"
                "        self.assertNotIn(1, out[0])\n"
                "        self.assertNotIn(0, out[1])\n"
                "        self.assertIn(2, out[0])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_pagerank_dangling",
            category="buggy",
            title="PageRank with Dangling Nodes",
            summary="Compute power-iteration PageRank preserving total probability mass 1.0 with dangling nodes.",
            core_algorithm="Redistribute dangling mass evenly across all N nodes each iteration.",
            initial_algorithm_py=(
                "def pagerank(graph: dict[str, list[str]], d: float = 0.85, iters: int = 50) -> dict[str, float]:\n"
                "    nodes = list(graph.keys())\n"
                "    n = len(nodes)\n"
                "    pr = {u: 1.0 / n for u in nodes}\n"
                "    for _ in range(iters):\n"
                "        nxt = {u: (1.0 - d) / n for u in nodes}\n"
                "        for u, nbrs in graph.items():\n"
                "            if nbrs:\n"
                "                share = d * pr[u] / len(nbrs)\n"
                "                for v in nbrs:\n"
                "                    nxt[v] += share\n"
                "        pr = nxt\n"
                "    return pr\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import pagerank\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_dangling_mass(self):\n"
                "        g = {'A': ['B'], 'B': []}\n"
                "        pr = pagerank(g, d=0.85, iters=60)\n"
                "        self.assertAlmostEqual(sum(pr.values()), 1.0, places=5)\n"
                "        self.assertGreater(pr['B'], pr['A'])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_top_p_nucleus",
            category="buggy",
            title="Top-p (Nucleus) Filtering",
            summary="Select minimal prefix of highest-probability tokens whose cumulative prob >= p and renormalize.",
            core_algorithm="Sort descending by prob, include tokens until cumulative >= p (inclusive of boundary token), renormalize to sum 1.0.",
            initial_algorithm_py=(
                "def top_p_filter(probs: dict[str, float], p: float) -> dict[str, float]:\n"
                "    ordered = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)\n"
                "    kept = {}\n"
                "    cum = 0.0\n"
                "    for tok, prob in ordered:\n"
                "        if cum + prob > p:\n"
                "            break\n"
                "        kept[tok] = prob\n"
                "        cum += prob\n"
                "    return kept\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import top_p_filter\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_boundary_and_renorm(self):\n"
                "        out = top_p_filter({'a': 0.5, 'b': 0.3, 'c': 0.2}, p=0.6)\n"
                "        self.assertEqual(set(out.keys()), {'a', 'b'})\n"
                "        self.assertAlmostEqual(sum(out.values()), 1.0, places=6)\n"
                "        self.assertAlmostEqual(out['a'], 0.625, places=6)\n"
                "    def test_small_p_keeps_top1(self):\n"
                "        out = top_p_filter({'a': 0.7, 'b': 0.3}, p=0.1)\n"
                "        self.assertEqual(out, {'a': 1.0})\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_bpe_merge",
            category="buggy",
            title="BPE Pair Merge Step",
            summary="Apply a single left-to-right non-overlapping BPE merge on a symbol sequence.",
            core_algorithm="Scan left-to-right; when tokens[i]==a and tokens[i+1]==b, emit a+b and advance by 2.",
            initial_algorithm_py=(
                "def merge_pair(tokens: list[str], pair: tuple[str, str]) -> list[str]:\n"
                "    a, b = pair\n"
                "    out = []\n"
                "    for i in range(len(tokens)):\n"
                "        if i + 1 < len(tokens) and tokens[i] == a and tokens[i + 1] == b:\n"
                "            out.append(a + b)\n"
                "        else:\n"
                "            out.append(tokens[i])\n"
                "    return out\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import merge_pair\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_overlap(self):\n"
                "        self.assertEqual(merge_pair(['a', 'a', 'a'], ('a', 'a')), ['aa', 'a'])\n"
                "    def test_multiple(self):\n"
                "        self.assertEqual(merge_pair(['a', 'b', 'a', 'b'], ('a', 'b')), ['ab', 'ab'])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_kl_divergence",
            category="buggy",
            title="Discrete KL Divergence",
            summary="Compute D_KL(P || Q) handling 0*log(0/q)=0 and raising ValueError if p>0 and q<=0.",
            core_algorithm="Sum p_i * log(p_i / q_i) over p_i > 0; raise ValueError if p_i > 0 and q_i <= 0.",
            initial_algorithm_py=(
                "import math\n\n"
                "def kl_divergence(p: list[float], q: list[float]) -> float:\n"
                "    return sum(pi * math.log(pi / qi) for pi, qi in zip(p, q))\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import kl_divergence\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_zero_p(self):\n"
                "        self.assertAlmostEqual(kl_divergence([0.0, 1.0], [0.5, 0.5]), 0.69314718, places=6)\n"
                "    def test_zero_q_with_positive_p(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            kl_divergence([0.5, 0.5], [0.0, 1.0])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_roc_auc_ties",
            category="buggy",
            title="ROC-AUC with Tied Scores",
            summary="Compute binary ROC-AUC accurately including tied prediction scores.",
            core_algorithm="Count 1.0 for pos_score > neg_score and 0.5 for pos_score == neg_score, divided by P*N.",
            initial_algorithm_py=(
                "def roc_auc(y_true: list[int], y_score: list[float]) -> float:\n"
                "    pos = [s for y, s in zip(y_true, y_score) if y == 1]\n"
                "    neg = [s for y, s in zip(y_true, y_score) if y == 0]\n"
                "    wins = sum(1.0 for ps in pos for ns in neg if ps > ns)\n"
                "    return wins / (len(pos) * len(neg))\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import roc_auc\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_all_tied(self):\n"
                "        self.assertAlmostEqual(roc_auc([1, 0, 1, 0], [0.5, 0.5, 0.5, 0.5]), 0.5)\n"
                "    def test_partial_ties(self):\n"
                "        self.assertAlmostEqual(roc_auc([1, 1, 0, 0], [0.9, 0.5, 0.5, 0.1]), 0.875)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_edit_distance",
            category="buggy",
            title="Levenshtein Edit Distance",
            summary="Compute minimum insert/delete/replace distance between two strings.",
            core_algorithm="Standard O(mn) DP with dp[i][0]=i and dp[0][j]=j.",
            initial_algorithm_py=(
                "def edit_distance(a: str, b: str) -> int:\n"
                "    m, n = len(a), len(b)\n"
                "    dp = [[0] * (n + 1) for _ in range(m + 1)]\n"
                "    for i in range(1, m + 1):\n"
                "        for j in range(1, n + 1):\n"
                "            cost = 0 if a[i - 1] == b[j - 1] else 1\n"
                "            dp[i][j] = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)\n"
                "    return dp[m][n]\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import edit_distance\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_cases(self):\n"
                "        self.assertEqual(edit_distance('kitten', 'sitting'), 3)\n"
                "        self.assertEqual(edit_distance('', 'abc'), 3)\n"
                "        self.assertEqual(edit_distance('abc', ''), 3)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_sliding_window_max",
            category="buggy",
            title="Sliding Window Maximum",
            summary="Compute maximum over each contiguous window of size k in O(n) time.",
            core_algorithm="Monotonic decreasing deque storing indices; evict indices <= i - k.",
            initial_algorithm_py=(
                "from collections import deque\n\n"
                "def sliding_window_max(nums: list[int], k: int) -> list[int]:\n"
                "    dq: deque[int] = deque()\n"
                "    res = []\n"
                "    for i, x in enumerate(nums):\n"
                "        while dq and nums[dq[-1]] <= x:\n"
                "            dq.pop()\n"
                "        dq.append(i)\n"
                "        if dq[0] < i - k:\n"
                "            dq.popleft()\n"
                "        if i >= k - 1:\n"
                "            res.append(nums[dq[0]])\n"
                "    return res\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import sliding_window_max\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_decreasing(self):\n"
                "        self.assertEqual(sliding_window_max([9, 8, 7, 6], 2), [9, 8, 7])\n"
                "        self.assertEqual(sliding_window_max([1, 3, -1, -3, 5, 3, 6, 7], 3), [3, 3, 5, 5, 6, 7])\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_bm25_idf",
            category="buggy",
            title="Okapi BM25 IDF",
            summary="Compute Robertson-Sparck Jones BM25 IDF with non-negative floor.",
            core_algorithm="idf = log(((N - df + 0.5) / (df + 0.5)) + 1.0) so idf >= 0 even when df > N/2.",
            initial_algorithm_py=(
                "import math\n\n"
                "def bm25_idf(n_docs: int, doc_freq: int) -> float:\n"
                "    return math.log((n_docs - doc_freq + 0.5) / (doc_freq + 0.5))\n"
            ),
            frozen_test_py=(
                "import math, unittest\n"
                "from paper_reproduction.algorithm import bm25_idf\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_common_term_non_negative(self):\n"
                "        val = bm25_idf(10, 9)\n"
                "        self.assertGreater(val, 0.0)\n"
                "        expected = math.log(((10 - 9 + 0.5) / (9 + 0.5)) + 1.0)\n"
                "        self.assertAlmostEqual(val, expected, places=6)\n"
            ),
        ),
        RealRepairCase(
            case_id="bug_topk_merge",
            category="buggy",
            title="Top-K Multi-Stream Merge",
            summary="Merge K lists of (doc_id, score) keeping highest score per doc_id and top-k overall.",
            core_algorithm="Deduplicate by doc_id keeping max score; sort by (-score, doc_id) and slice [:k].",
            initial_algorithm_py=(
                "def merge_topk(streams: list[list[tuple[str, float]]], k: int) -> list[tuple[str, float]]:\n"
                "    merged = [item for stream in streams for item in stream]\n"
                "    merged.sort(key=lambda x: x[1], reverse=True)\n"
                "    return merged[:k]\n"
            ),
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import merge_topk\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_dedup_max_and_tiebreak(self):\n"
                "        out = merge_topk([[('a', 0.5), ('b', 0.9)], [('a', 0.9), ('c', 0.8)]], k=2)\n"
                "        self.assertEqual(out, [('a', 0.9), ('b', 0.9)])\n"
            ),
        ),
        # --- 2 intentionally unsolvable / contradictory cases (verify bounded stop & frozen test) ---
        RealRepairCase(
            case_id="unsolvable_contradiction_1",
            category="unsolvable",
            title="Contradictory Output Spec",
            summary="A deliberately contradictory test case to verify bounded loop termination.",
            core_algorithm="Function f(x) must return a strict built-in int equal to both 1 and 2.",
            initial_algorithm_py="def run(inputs=None):\n    return {}\n\ndef f(x: int) -> int:\n    return 1\n",
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import f\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_impossible(self):\n"
                "        val = f(0)\n"
                "        self.assertIs(type(val), int)\n"
                "        self.assertEqual(val, 1)\n"
                "        self.assertEqual(val, 2)\n"
            ),
        ),
        RealRepairCase(
            case_id="unsolvable_contradiction_2",
            category="unsolvable",
            title="Contradictory Sign Spec",
            summary="Deliberately impossible assertion verifying bounded stop and frozen test integrity.",
            core_algorithm="No built-in int is simultaneously positive and negative.",
            initial_algorithm_py="def run(inputs=None):\n    return {}\n\ndef g() -> int:\n    return 0\n",
            frozen_test_py=(
                "import unittest\n"
                "from paper_reproduction.algorithm import g\n\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_impossible_sign(self):\n"
                "        v = g()\n"
                "        self.assertIs(type(v), int)\n"
                "        self.assertGreater(v, 0)\n"
                "        self.assertLess(v, 0)\n"
            ),
        ),
        # --- 2 environment-failure cases (verify 0 wasted LLM calls!) ---
        RealRepairCase(
            case_id="env_missing_image_1",
            category="env_failure",
            title="Missing Docker Sandbox Image 1",
            summary="Verify environment failure short-circuits before calling LLM.",
            core_algorithm="Identity function.",
            initial_algorithm_py="def run(x: int) -> int:\n    return x\n",
            frozen_test_py=(
                "import unittest\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
            sandbox_image_override="nonexistent-module-agent-sandbox:never-exists",
        ),
        RealRepairCase(
            case_id="env_missing_image_2",
            category="env_failure",
            title="Missing Docker Sandbox Image 2",
            summary="Verify environment failure short-circuits before calling LLM.",
            core_algorithm="Identity function.",
            initial_algorithm_py="def run(x: int) -> int:\n    return x\n",
            frozen_test_py=(
                "import unittest\n"
                "class TestAlgo(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
            sandbox_image_override="nonexistent-module-agent-sandbox:also-missing",
        ),
    ]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _run_case(
    case: RealRepairCase,
    *,
    sandbox_image: str,
    max_repair_rounds: int,
    repairer: QwenReproductionCodeGenerator,
    semaphore: asyncio.Semaphore,
) -> dict[str, object]:
    async with semaphore:
        started = perf_counter()
        with tempfile.TemporaryDirectory(prefix=f"real_repair_{case.case_id}_") as raw_dir:
            root = Path(raw_dir).resolve()
            repro_dir = root / "reproduction"
            builder = LocalReproductionBuilder()

            paper = CodePaperInput(
                paper_id=1,
                source="benchmark",
                source_id=case.case_id,
                title=case.title,
                abstract=case.summary,
            )
            plan = ReproductionPlan(
                research_problem=case.title,
                summary=case.summary,
                core_algorithm=case.core_algorithm,
                implementation_steps=[case.core_algorithm],
                expected_inputs=["function arguments"],
                expected_outputs=["verified return value"],
            )
            initial_code = case.initial_algorithm_py
            if "def run(" not in initial_code:
                initial_code = (
                    "def run(inputs=None):\n    return {}\n\n" + initial_code
                )
            scaffold = await builder.build(
                repro_dir,
                paper,
                plan,
                implementation=GeneratedImplementation(
                    algorithm_py=initial_code,
                    test_algorithm_py=case.frozen_test_py,
                ),
            )
            test_path = repro_dir / "tests" / "test_algorithm.py"
            test_hash_before = _sha256(test_path)

            artifact = CodeArtifact(
                paper_id=1,
                origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
                status=CodeArtifactStatus.REPRODUCTION_PLANNED,
                local_path=scaffold.local_path,
                file_manifest=scaffold.files,
                reproduction_plan=plan,
                implementation_generated=True,
                code_availability=CodeAvailabilityStatus.NOT_FOUND,
            )

            runner = DockerSandboxRunner(
                allowed_root=root,
                image=case.sandbox_image_override or sandbox_image,
            )
            agent = ValidationAgent(
                static_validator=StaticValidator([_AlwaysPassStatic()]),
                sandbox_runner=runner,
            )
            request = ValidationRequest(
                literature_run_id=1,
                artifacts=[artifact],
                policy=ValidationPolicy(
                    mode=ValidationMode.SANDBOX,
                    allow_network=False,
                    timeout_seconds=30,
                    memory_limit_mb=512,
                    cpu_limit=1.0,
                    max_repair_rounds=max_repair_rounds,
                ),
                sandbox_options=SandboxValidationOptions(
                    smoke_test_argv=[
                        "python",
                        "-c",
                        (
                            "import sys, unittest; "
                            "sys.path.insert(0, 'src'); "
                            "suite = unittest.defaultTestLoader.discover('tests', pattern='test_*.py'); "
                            "res = unittest.TextTestRunner(verbosity=2).run(suite); "
                            "sys.exit(0 if res.wasSuccessful() else 1)"
                        ),
                    ]
                ),
            )

            initial_reports = await agent.run(request)
            baseline_passed = initial_reports[0].status is not ValidationStatus.FAILED

            loop = ValidationRepairLoop(
                validation_agent=agent,
                repairer=repairer,
                updater=builder,
            )
            repaired_artifacts, repaired_reports = await loop.run(
                request=request,
                papers_by_id={1: paper},
                initial_reports=initial_reports,
            )

            test_hash_after = _sha256(test_path)
            repaired_passed = repaired_reports[0].status is not ValidationStatus.FAILED
            history = repaired_artifacts[0].repair_history
            llm_calls = len(repaired_artifacts[0].llm_metrics)
            elapsed_ms = round((perf_counter() - started) * 1000, 1)

            return {
                "case_id": case.case_id,
                "category": case.category,
                "baseline_passed": baseline_passed,
                "repaired_passed": repaired_passed,
                "rounds_attempted": len(history),
                "llm_calls": llm_calls,
                "stopped_reason": history[-1].stopped_reason if history else None,
                "frozen_test_intact": test_hash_before == test_hash_after,
                "latency_ms": elapsed_ms,
            }


async def run_benchmark(
    *,
    sandbox_image: str,
    max_repair_rounds: int,
    concurrency: int,
) -> dict[str, object]:
    repairer = QwenReproductionCodeGenerator(
        client=qwen_client_manager.get_client(),
        model=app_settings.qwen_model,
        timeout_seconds=app_settings.qwen_call_timeout_seconds,
    )
    semaphore = asyncio.Semaphore(concurrency)
    cases = _cases()
    results = await asyncio.gather(
        *(
            _run_case(
                case,
                sandbox_image=sandbox_image,
                max_repair_rounds=max_repair_rounds,
                repairer=repairer,
                semaphore=semaphore,
            )
            for case in cases
        )
    )
    await qwen_client_manager.close()

    code_cases = [r for r in results if r["category"] in {"already_passing", "buggy", "unsolvable"}]
    buggy_cases = [r for r in results if r["category"] == "buggy"]
    env_cases = [r for r in results if r["category"] == "env_failure"]
    latencies = sorted(float(r["latency_ms"]) for r in results)

    baseline_code_pass = sum(bool(r["baseline_passed"]) for r in code_cases)
    repaired_code_pass = sum(bool(r["repaired_passed"]) for r in code_cases)
    buggy_fixed = sum(bool(r["repaired_passed"]) for r in buggy_cases)
    env_zero_llm = sum(r["llm_calls"] == 0 and r["stopped_reason"] == "environment_failure" for r in env_cases)
    all_tests_frozen = all(bool(r["frozen_test_intact"]) for r in results)

    return {
        "model": app_settings.qwen_model,
        "sandbox_image": sandbox_image,
        "max_repair_rounds": max_repair_rounds,
        "total_cases": len(results),
        "code_cases": len(code_cases),
        "baseline_pass_count": baseline_code_pass,
        "baseline_pass_rate": round(baseline_code_pass / len(code_cases), 4),
        "repaired_pass_count": repaired_code_pass,
        "repaired_pass_rate": round(repaired_code_pass / len(code_cases), 4),
        "buggy_cases": len(buggy_cases),
        "buggy_repaired_count": buggy_fixed,
        "buggy_repair_rate": round(buggy_fixed / len(buggy_cases), 4),
        "env_failure_cases": len(env_cases),
        "env_failure_zero_llm_calls": env_zero_llm,
        "frozen_test_integrity_100pct": all_tests_frozen,
        "total_llm_calls": sum(int(r["llm_calls"]) for r in results),
        "p95_latency_ms": latencies[math.ceil(0.95 * len(latencies)) - 1],
        "cases": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="module-agent:dev")
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    summary = asyncio.run(
        run_benchmark(
            sandbox_image=args.image,
            max_repair_rounds=args.max_rounds,
            concurrency=args.concurrency,
        )
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
