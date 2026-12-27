"""ResolveDesk agent core package."""

from resolvedesk_core.decisions import (
    ChecklistItem,
    Decision,
    DecisionEnvelope,
    Event,
    HandoverDecision,
    ReplyDecision,
    ToolRequestDecision,
    ToolResultEvent,
    UnderstandOutput,
    UserMessageEvent,
    parse_decision_json,
    parse_understand_json,
)
from resolvedesk_core.graph import AgentCore, ResolveDeskAgentCore
from resolvedesk_core.ports import (
    ModelMessage,
    ModelPort,
    ModelResponse,
    ModelUsage,
    PassageReranker,
    PolicyPassage,
    PolicyRetriever,
    TextEmbedder,
    ToolSpec,
)
from resolvedesk_core.prompts import (
    PROMPT_VERSION,
    build_decide_messages,
    build_understand_messages,
    format_tools_block,
    load_prompt_template,
)
from resolvedesk_core.state import (
    CaseLimits,
    CaseState,
    EvidenceSnippet,
    ToolObservation,
    compute_checklist_fingerprint,
    new_case_state,
)

__version__ = "0.1.0"

__all__ = [
    "PROMPT_VERSION",
    "AgentCore",
    "CaseLimits",
    "CaseState",
    "ChecklistItem",
    "Decision",
    "DecisionEnvelope",
    "Event",
    "EvidenceSnippet",
    "HandoverDecision",
    "ModelMessage",
    "ModelPort",
    "ModelResponse",
    "ModelUsage",
    "PassageReranker",
    "PolicyPassage",
    "PolicyRetriever",
    "ReplyDecision",
    "ResolveDeskAgentCore",
    "TextEmbedder",
    "ToolObservation",
    "ToolRequestDecision",
    "ToolResultEvent",
    "ToolSpec",
    "UnderstandOutput",
    "UserMessageEvent",
    "__version__",
    "build_decide_messages",
    "build_understand_messages",
    "compute_checklist_fingerprint",
    "format_tools_block",
    "load_prompt_template",
    "new_case_state",
    "parse_decision_json",
    "parse_understand_json",
]
