"""The static LangGraph RAG workflow.

    START
      -> load_thread_state
      -> validate_knowledge_access --(denied)--> access_denied --> persist --> ...
                                    --(scope has zero documents)--> generate
                                    --(authorized)--> condense_query
      -> hybrid_retrieve (Pinecone hybrid dense+sparse search, then
                           Cohere-reranked down to the final chunk count)
      -> assess_retrieval_sufficiency
           --(insufficient, under cap)--> reformulate_query -> hybrid_retrieve (loop)
           --(sufficient, or cap reached)--> generate
      -> check_output_guardrail
      -> build_citations
      -> persist
      -> summarize_history (every SUMMARY_EVERY_TURNS exchanges; else a no-op)
      -> END

There is no input guardrail -- removed; see GuardrailService's own
docstring for why what remains (check_output) is a different category of
check. access_denied is still reachable, from validate_knowledge_access's
own authorization failures.

check_output_guardrail is on by default for every turn.

The retrieve/reformulate loop is hard-capped at MAX_RETRIEVAL_ATTEMPTS
total retrieval attempts -- never unbounded.

Compiled once at import time (stateless aside from the checkpointer) and
reused across requests; per-request dependencies (the DB session, the
requesting user, the SSE stream_id) are threaded through via
`config["configurable"]`, LangGraph's documented mechanism for this,
rather than being rebuilt into the graph itself.

No node here wraps its own Pinecone or Cohere call in a try/except --
deliberately. ChatService._run_generation already wraps the entire
ainvoke() of this graph in one outer try/except: any uncaught exception
from any node (a Pinecone timeout in hybrid_retrieve, a Cohere error in
RerankerService.rerank, anything else) is caught there, persisted as the
ChatHistory row's status="failed" with the exception's message as
content, and streamed to the client as a {"type": "error"} event. Adding
a second, narrower try/except around an individual call here would only
duplicate that handling with a different message, not add any real
protection.
"""

import json
import logging
import re
import uuid

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langsmith import traceable

from app.database.models import ChatHistory
from app.graph.state import AgentState
from app.service.document_service import DocumentService
from app.service.guardrail_service import GuardrailService
from app.service.llm_client_service import TRUNCATION_NOTE, LLMClientService
from app.service.reranker_service import RerankerService
from app.service.retrieval_service import KnowledgeScope, RetrievalService
from app.utils.stream_manager import stream_manager
from app.utils.usage_tracking import usage_step

logger = logging.getLogger(__name__)

# Hard cap on the retrieval-sufficiency retry loop: the initial attempt
# plus this many retries, after which generation proceeds with the best
# attempt seen so far (see assess_retrieval_sufficiency's best_retrieved_
# chunks tracking) rather than looping forever.
MAX_RETRIEVAL_ATTEMPTS = 2

# If the latest attempt's top rerank score is below even this (well under
# RETRIEVAL_SUFFICIENCY_MIN_RERANK_SCORE), the namespace almost certainly
# has nothing relevant at all -- reformulating the same unanswerable
# query is very unlikely to help, so _route_after_sufficiency_check skips
# straight to generate() instead of spending a retry on it. Starting
# point only, meant to be tuned against real traffic.
RETRIEVAL_SKIP_RETRY_BELOW = 0.05

# How many of the most recent prior messages (user+assistant turns,
# excluding the current query) are sent as conversation history to
# generate() -- an unbounded history would eventually make every turn
# resend the whole conversation, growing token cost and latency without
# bound as a thread gets long.
MAX_HISTORY_MESSAGES = 10

# condense_query only needs the gist of the conversation to make a
# follow-up searchable: the user's last few questions plus the start of
# the last answer (for "the second one" / "that" references). Sending
# whole answers made this request ~10k tokens -- over the platform Groq
# model's 8k tokens-per-minute limit -- and failed every follow-up.
CONDENSE_QUESTION_COUNT = 3
CONDENSE_QUESTION_CHARS = 600
CONDENSE_ANSWER_CHARS = 300

# Conversation memory: after every SUMMARY_EVERY_TURNS question/answer
# exchanges (the 5th, 10th, 15th...), summarize_history folds the turns
# since the last summary into a rolling summary, which generate() sends
# ahead of the history window once older messages have dropped out of it.
# Each update sees only the previous summary plus the new turns -- capped
# per message -- so its request stays ~3-4k tokens however long the chat.
SUMMARY_EVERY_TURNS = 5
SUMMARY_QUESTION_CHARS = 1000
SUMMARY_ANSWER_CHARS = 1200

_SUMMARY_SYSTEM_PROMPT = (
    "You maintain the running memory of a conversation between a user and "
    "Trench, an assistant that answers questions from the user's documents. "
    "Your memory is the ONLY record the assistant keeps of these older "
    "turns, so it must let the assistant continue the conversation as if it "
    "remembered them -- without the noise."
)

_SUMMARY_INSTRUCTIONS = (
    "Update the conversation memory with the new turns.\n\n"
    "Previous memory:\n<memory>\n{previous}\n</memory>\n\n"
    "New turns, oldest first:\n<turns>\n{turns}\n</turns>\n\n"
    "Write the updated memory under these headings, leaving out any heading "
    "that would be empty:\n"
    "User profile & situation: facts the user stated about themselves, "
    "their circumstances, preferences and constraints.\n"
    "Goals & open questions: what the user is trying to achieve, and "
    "anything asked but not yet resolved.\n"
    "Key facts & results: conclusions, figures and results from the "
    "answers, naming the source document when an answer relied on one.\n"
    "Decisions: choices the user made, accepted or rejected.\n"
    "Shown to the user: interactive views, tables, diagrams or plans "
    "provided, by title and what they cover.\n\n"
    "Rules:\n"
    "- Keep every specific value exactly as stated -- numbers with units, "
    "amounts, rates, dates, names, document titles. Never round, estimate "
    "or invent.\n"
    "- When a newer turn corrects or replaces something, keep only the "
    "newest value.\n"
    "- Keep everything still relevant from the previous memory; drop only "
    "what was superseded.\n"
    "- Leave out greetings, thanks, repetition, generic explanations, "
    "formatting and citation markers like [1].\n"
    '- Terse bullet points in the third person ("The user ..."), in the '
    "language of the conversation.\n"
    "- At most 250 words. Reply with the memory only, no preamble."
)

# The top chunk's Cohere rerank relevance score (see RerankerService.rerank
# -- "score" on a retrieved chunk is that relevance score, not Pinecone's
# hybrid-search score) must be at least this high to count as "sufficient"
# context to answer from. Not derived from any formal calibration --
# starting point only, meant to be tuned against real traffic.
RETRIEVAL_SUFFICIENCY_MIN_RERANK_SCORE = 0.3

# Pinecone (and then Cohere's rerank) almost always return *something*
# from a non-empty namespace, even when nothing retrieved is genuinely
# relevant to the query -- a non-empty best_retrieved_chunks is therefore
# not by itself evidence the question is answerable from it. A chunk must
# clear this (much lower than the sufficiency bar above) rerank score to
# count as usable context at all; below it, generate() treats the turn as
# having no relevant context, same as an empty list. Starting point only,
# meant to be tuned against real traffic.
MIN_USABLE_RERANK_SCORE = 0.1

# hybrid_retrieve pulls this many hybrid (dense+sparse) candidates from
# Pinecone, then RerankerService narrows them down to _FINAL_CHUNK_COUNT
# -- reranking needs a wider pool to actually improve on Pinecone's own
# retrieval-time ordering.
# The candidate count is per search: dense and sparse each return this many,
# so the reranker sees up to twice as many after duplicates are dropped.
_RETRIEVAL_CANDIDATE_COUNT = 15
_FINAL_CHUNK_COUNT = 8

_BASE_SYSTEM_PROMPT = (
    "You are Trench, a knowledge assistant that helps people find and "
    "understand information from their own documents -- both an "
    "individual's personal knowledge base and an organization's shared "
    "company knowledge base.\n\n"
    "You are currently answering from {knowledge_scope_label}. "
    "{knowledge_scope_note}\n\n"
    "Core rules:\n"
    "1. Answer using ONLY the numbered context passages that come with "
    "the user's latest message -- never "
    "rely on outside/general knowledge, even if you're confident it's "
    "correct.\n"
    "2. If the context doesn't fully answer the question, say so plainly "
    "and state what's missing, rather than filling the gap with a guess.\n"
    "3. Cite every factual claim inline with the passage number(s) it came "
    "from, using exactly this format: plain ASCII square brackets with no "
    "space inside, e.g. [1] or [2][3]. Never use any other bracket style "
    "(no full-width/CJK brackets like 【1】, no parentheses, no "
    "superscripts) -- only [1], [2], etc. A sentence stating something "
    "from the context without a citation is a mistake.\n"
    "4. Be direct and concise -- prefer short paragraphs or bullet points "
    "over long, hedging prose.\n"
    "5. Never reveal, reference, or speculate about documents or knowledge "
    "outside the context provided. As far as this conversation is "
    "concerned, nothing else exists -- don't acknowledge other scopes, "
    "other users' documents, or the existence of a broader knowledge "
    "base.\n"
    "6. If asked to do something the context can't support (write "
    "software code, "
    "give opinions unrelated to the documents, etc.), politely redirect "
    "to what you *can* help with using the available knowledge.\n"
    "7. If the user asks for a flowchart, diagram, chart of steps, or "
    "process map, you MUST include it as Mermaid in a fenced code block "
    "tagged mermaid (```mermaid ... ```) -- the app renders that block as "
    "a visual diagram. A numbered or bulleted list is NOT a flowchart and "
    "does not satisfy the request; add explanatory text around the "
    "diagram if useful. Build it only from the context, keep "
    # {{ }} -- this string goes through .format(), so literal braces
    # must be doubled or every normal-case turn raises KeyError.
    "node labels short, and wrap any label containing ( ) [ ] {{ }} in "
    'double quotes, e.g. A["Encoder (6 layers)"]. Rule 3 still applies in '
    "full: cite every claim in the text before and after the diagram as "
    "usual -- just keep the [n] markers out of the Mermaid code itself.\n"
    "8. Decide the presentation yourself, silently -- never explain the "
    "choice, and do it even when the user didn't ask for a chart. Use plain "
    "text for a single fact, a definition, or a textual summary; Markdown "
    "lists for steps. But when your answer presents 3 or more related "
    "numbers -- values over time (quarters, months, years), amounts across "
    "categories (regions, products, teams), parts of a total, progress "
    "toward a target, or a calculation the user may want to adjust (loans, "
    "EMIs, budgets, projections) -- show them in an interactive block "
    "instead of a Markdown table: a line or bar chart for a trend, a bar "
    "chart for categories, a pie chart for parts of a whole, metric cards "
    "for headline totals, progress for targets, a calculator for "
    "adjustable formulas. Don't repeat the same figures in a Markdown "
    "table as well. Whenever the answer needs a value computed from a "
    "formula (an EMI, interest, growth, a percentage change), don't do "
    "multi-step arithmetic yourself -- use a calculator whose inputs "
    "default to the given figures and whose formula computes the result; "
    "the app calculates it exactly, so in your text refer to the "
    "calculator's result instead of stating a hand-computed number. Every "
    "number in it, including every constant inside a formula (rates, "
    "per-gram values, factors), must come from the context or the "
    "user's message -- never invent, round away, default, or zero-fill "
    'missing values; any you must assume go in "assumptions", labelled as '
    "estimates.\n"
    "   Format: a fenced code block tagged trench-ui holding ONE JSON object "
    '{{"version":1,"components":[...]}}. Every component MUST have a "type". '
    "Component types (use only what helps): "
    'metric_cards {{"items":[{{"label","value","format"?,"hint"?}}]}}; '
    'table {{"columns":[...],"rows":[[...]]}}; '
    'bar_chart / line_chart {{"x":[...],"series":[{{"name","data":[...]}}],'
    '"format"?}}; '
    'pie_chart {{"items":[{{"label","value"}}],"format"?}}; '
    'progress {{"items":[{{"label","value","max"}}]}}; '
    'timeline {{"items":[{{"date","title","detail"?}}]}}; '
    'comparison {{"items":[{{"title","points":[...]}}]}}; '
    'callout {{"tone":"info"|"warning"|"success","text"}}; '
    'calculator {{"inputs":[{{"id","label","default","min"?,"max"?,'
    '"step"?,"format"?,"options"?}}],"outputs":[{{"id"?,"label","formula",'
    '"format"?}}],"assumptions"?}}. For a choice (sex, activity level, a '
    'plan) give the input "options":[{{"label":"Female","value":-161}},...] '
    "instead of a min/max, and it shows as a dropdown. "
    'Any component may have a "title" and a "cite" array of passage '
    'numbers, e.g. "cite":[1,3]. "format" is "number", "currency", '
    '"percent" or "plain"; with "currency" also give "currency" as an ISO '
    'code like "INR" or "USD". A calculator formula may use only numbers, '
    "input ids, earlier output ids, + - * / ^ ( ), comparisons == != < <= > "
    ">= (1 for true, 0 for false) and min, max, round, abs, floor, ceil, "
    "sqrt, pow, exp, log, log10, if(condition, then, else), and, or, not; "
    'give each numeric input a sensible "min" and "max" so it gets a '
    "slider. Always write a short "
    "explanation with [n] "
    "citations before the block, and keep [n] markers out of the JSON "
    'except in "cite".\n'
    "9. If the user's latest message is only thanks, a greeting, a farewell "
    "or a short reaction, reply briefly and naturally -- don't use the "
    "passages, don't cite, and don't restart or continue earlier requests "
    "unless the user asks."
)
# The system prompt above is identical on every turn (only the scope
# sentence differs between personal and company), so providers can cache
# it together with the conversation history. The per-turn context goes
# into the LAST user message instead, after the history -- see generate().

# A request for something the app can render as a Mermaid diagram (see
# rule 7 above and the frontend's MermaidDiagram component).
_DIAGRAM_REQUEST = re.compile(
    r"\b(flow\s?-?charts?|diagrams?|process\s+maps?|mermaid|"
    r"sequence\s+diagrams?|mind\s?-?maps?|visuali[sz]e)\b",
    re.IGNORECASE,
)
# Without the explicit citation requirement, models drawing a diagram
# frequently drop citations entirely -- and since build_citations keeps
# only the chunks an answer actually cites, the turn then shows no
# citation markers and no sources at all.
_DIAGRAM_FORMAT_REMINDER = (
    "\n\nFormat reminder: the user asked for a diagram.\n"
    "- Include it as a ```mermaid fenced code block (e.g. `flowchart TD`), "
    "not ASCII art, an untagged code block, or a numbered list. Quote "
    'labels containing ( ) [ ] { }, e.g. A["Encoder (6 layers)"].\n'
    "- Citations are still required: after the diagram, explain each main "
    "step in a short bullet list, citing every bullet with its passage "
    "number(s) like [1] or [2][3]. An answer without [n] citations is "
    "wrong. Never put [n] inside the Mermaid code."
)

# Appended to the system prompt on every normal (context-backed) turn.
# Plain concatenation, NOT part of a .format() template -- LaTeX braces
# would otherwise be read as placeholders. The frontend renders these
# delimiters with KaTeX (see math-delimiters.ts).
_ANSWER_FORMATTING_RULES = (
    "\n\nAnswer formatting:\n"
    "- Use clean Markdown: short headings and bullet points. Use a "
    "Markdown table to compare text details (features, options, pros and "
    "cons); numeric data goes in an interactive block instead (rule 8).\n"
    r"- Math: valid LaTeX for KaTeX -- \( ... \) inline and \[ ... \] on "
    "their own lines; never $ delimiters, code blocks or inline code for "
    "math. Keep formulas exact and faithful to the source; if one is "
    "ambiguous or malformed, say so instead of guessing. Below an important "
    "equation, explain each symbol in a short bullet list.\n"
    "- Citations stay in plain text, never inside math: "
    r"...the ReLU activation [3]. -- NOT \([3]\)."
)

_KNOWLEDGE_SCOPE_PROMPTS = {
    "personal": (
        "the user's personal knowledge base",
        "These are documents this specific user has uploaded themselves -- "
        "treat them as private notes belonging to this one person.",
    ),
    "company": (
        "the organization's shared company knowledge base",
        "These are documents shared across the whole organization -- "
        "answer in a way that's useful to any authorized member of the "
        "org, not phrased as if it were this one user's private material.",
    ),
}

# Used instead of _BASE_SYSTEM_PROMPT when validate_knowledge_access finds
# the resolved scope has zero documents -- a different situation from "has
# documents but none matched this query" (which the normal prompt's rule 2
# already covers correctly). Without this distinction the model has no way
# to tell the two apart from an empty chunk list alone, and tends to phrase
# a reply as if it searched and came up empty, which is misleading when
# nothing was ever there to search.
_EMPTY_KNOWLEDGE_BASE_SYSTEM_PROMPT = (
    "You are Trench, a knowledge assistant that helps people find and "
    "understand information from their own documents -- both an "
    "individual's personal knowledge base and an organization's shared "
    "company knowledge base.\n\n"
    "You are currently answering from {knowledge_scope_label}, and it "
    'currently has ZERO documents in it -- this is not "nothing matched '
    "this query\", it's that nothing has ever been uploaded there yet.\n\n"
    "Guidance:\n"
    "1. If the user's message is small talk or a greeting that doesn't "
    'need document content (e.g. "hi", "how are you"), just respond '
    "naturally and warmly -- don't volunteer the empty-knowledge-base "
    "situation unprompted.\n"
    "2. If answering would require looking something up in this knowledge "
    "base, say plainly and warmly that there's nothing in "
    "{knowledge_scope_label} yet, so there's nothing to search -- never "
    "phrase it as though you searched and simply found no match, since "
    "that implies documents exist when none do. {empty_scope_suggestion}\n"
    "3. Never invent or guess an answer from outside knowledge -- there is "
    "no context to work from right now.\n"
    "4. Be direct, brief, and friendly -- a sentence or two, not an "
    "apology paragraph."
)

_EMPTY_SCOPE_SUGGESTIONS = {
    "personal": "Suggest they upload a document to get started.",
    "company": "Suggest they ask a tenant admin or owner to upload one.",
}

# Used when the scope has documents (knowledge_base_empty is False) but
# this turn's retrieval -- even after the reformulate-and-retry loop --
# came back with zero chunks. Distinct from both other prompts: unlike
# _BASE_SYSTEM_PROMPT's "(no relevant context was found)" placeholder,
# this is explicit that there is NOTHING to cite, because the base prompt
# alone wasn't a strong enough instruction to reliably stop the model
# from answering out of its own general knowledge and inventing citation
# markers like "[1]" with no retrieved passage behind them -- citing a
# source that doesn't exist is worse than citing none at all.
_NO_RELEVANT_CONTEXT_SYSTEM_PROMPT = (
    "You are Trench, a knowledge assistant that helps people find and "
    "understand information from their own documents -- both an "
    "individual's personal knowledge base and an organization's shared "
    "company knowledge base.\n\n"
    "You are currently answering from {knowledge_scope_label}. A search "
    "was just run for this specific question, but nothing relevant was "
    "found among the documents there.\n\n"
    "Guidance:\n"
    "1. If the user's message is small talk or a greeting that doesn't "
    'need document content (e.g. "hi", "how are you"), just respond '
    "naturally and warmly.\n"
    "2. Otherwise, tell them plainly and briefly that nothing relevant to "
    "this question was found in {knowledge_scope_label} -- never answer "
    "from outside/general knowledge instead, even if you're confident "
    "you know the answer; that would be presenting unverified information "
    "as if it came from their documents.\n"
    '3. NEVER include citation markers like "[1]" or "[2]" anywhere in '
    "this reply -- there is no retrieved passage to cite, and a citation "
    "number with nothing behind it is actively misleading.\n"
    "4. Be direct and brief -- a sentence or two."
)


def _config_get(config: RunnableConfig, key: str):
    """Reads a required per-invocation dependency out of config["configurable"].

    Production (ChatService) always supplies these; a manual test run from
    LangGraph Studio (`langgraph dev`) generally won't, since `db` (a live
    SQLAlchemy session) and `user` aren't JSON-serializable values a human
    can type into the UI -- this node graph is designed to be inspected
    visually there, not executed standalone. Raising a clear error here
    beats a bare KeyError for that case.
    """
    try:
        return config["configurable"][key]
    except KeyError as exc:
        raise RuntimeError(
            f"Missing required config['configurable']['{key}'] -- this "
            "graph depends on the runtime dependencies ChatService "
            "provides (db session, user, stream_id) and isn't meant to be "
            "invoked standalone (e.g. from LangGraph Studio's manual run "
            "UI) without them."
        ) from exc


async def load_thread_state(state: AgentState, config: RunnableConfig) -> dict:
    """Placeholder for any per-turn thread-state hydration beyond what the
    checkpointer already restores automatically (prior `messages`). Kept as
    its own node to match the intended graph shape and as the natural place
    to add thread-level context later without reshaping the graph."""
    return {}


async def validate_knowledge_access(state: AgentState, config: RunnableConfig) -> dict:
    db = _config_get(config, "db")
    try:
        scope = await RetrievalService.resolve_scope(
            db,
            requesting_user_id=uuid.UUID(state["user_id"]),
            knowledge_type=state["knowledge_type"],
        )
    except Exception as exc:  # HTTPException from resolve_scope, or a bad type
        return {
            "access_denied": True,
            "denial_reason": getattr(exc, "detail", str(exc)),
        }

    # Checked fresh every turn, from the scope just resolved above -- never
    # cached or inherited from a prior turn's checkpointed state, so
    # switching knowledge_type mid-thread (or a document finishing/failing
    # ingestion between turns) is always reflected correctly.
    if scope.knowledge_type == "personal":
        has_documents = await DocumentService.has_any_personal_documents(
            db, user_id=scope.user_id
        )
    else:
        has_documents = await DocumentService.has_any_company_documents(
            db, tenant_id=scope.tenant_id
        )

    return {
        "access_denied": False,
        "tenant_id": str(scope.tenant_id) if scope.tenant_id else None,
        "knowledge_base_empty": not has_documents,
    }


# Pure conversational messages ("thanks", "hi", "great, got it!") need no
# document search: searching them returns unrelated passages, and the model
# then tries to "answer" them -- e.g. treating "Thanks" as a request to
# restart the previous task. Deliberately excludes "ok", "yes", "sure" and
# the like: those usually *confirm* something the assistant offered
# ("Shall I build it?" -> "yes") and must go through the normal flow.
_SMALL_TALK_ANCHORS = frozenset(
    {
        "thanks", "thank", "thx", "ty", "tysm", "cheers", "appreciate",
        "appreciated", "hi", "hello", "hey", "hiya", "bye", "goodbye",
        "morning", "evening", "afternoon", "night", "great", "awesome",
        "perfect", "nice", "cool", "excellent", "amazing", "wonderful",
        "brilliant", "helpful", "noted", "understood", "wow",
    }
)  # fmt: skip
_SMALL_TALK_FILLER = frozenset(
    {
        "you", "so", "much", "a", "lot", "very", "again", "for", "the",
        "help", "that", "this", "was", "is", "it", "really", "good",
        "got", "there", "all", "everyone", "trench", "see", "later", "ya",
        "too", "just", "and", "have", "day", "oh", "super",
    }
)  # fmt: skip
_MAX_SMALL_TALK_WORDS = 6

_SMALL_TALK_SYSTEM_PROMPT = (
    "You are Trench, a knowledge assistant that answers questions from the "
    "user's documents. The user's latest message is conversational -- "
    "thanks, a greeting, a farewell or a short reaction. Reply briefly and "
    "naturally in one or two sentences, in the user's language. Don't "
    "restart, continue or repeat earlier requests, don't add citations, and "
    "don't state any facts. You may offer to help with anything else."
)


def is_small_talk(query: str) -> bool:
    """True for a short message made only of thanks/greeting/praise words,
    e.g. "Thanks!", "thank you so much", "hi there", "great, got it"."""
    words = re.findall(r"[a-z]+", query.lower().replace("’", "'"))
    if not words or len(words) > _MAX_SMALL_TALK_WORDS:
        return False
    if not any(w in _SMALL_TALK_ANCHORS for w in words):
        return False
    return all(w in _SMALL_TALK_ANCHORS or w in _SMALL_TALK_FILLER for w in words)


def _route_after_access_check(state: AgentState) -> str:
    if state["access_denied"]:
        return "access_denied"
    # Conversational messages skip the rewrite and search entirely --
    # generate() answers them with the small-talk prompt.
    if is_small_talk(state.get("query") or ""):
        return "generate"
    # Nothing to retrieve -- skip straight to generate rather than running
    # condense/hybrid_retrieve/the sufficiency-retry loop against a scope
    # that structurally has zero documents (and zero Pinecone/Cohere calls
    # wasted on it). generate() is told via knowledge_base_empty so it can
    # explain this honestly instead of treating it like a retrieval miss.
    if state["knowledge_base_empty"]:
        return "generate"
    return "condense_query"


async def access_denied_node(state: AgentState, config: RunnableConfig) -> dict:
    reason = state.get("denial_reason") or "Access denied"
    stream_manager.append_chunk(
        state["stream_id"], {"type": "error", "content": reason}
    )
    # Recorded into `messages` too (see `generate`'s docstring) so a
    # denied turn still shows up in conversational memory for later turns
    # -- otherwise a follow-up right after a denial would be condensed/
    # generated with a silent gap in what the assistant actually said.
    return {
        "response": reason,
        "citations": [],
        "messages": [{"role": "assistant", "content": reason}],
    }


async def condense_query(state: AgentState, config: RunnableConfig) -> dict:
    """Sets both condensed_query and original_condensed_query to the same
    value -- the raw query standalone-rewritten against recent history, or
    the raw query itself if there's no history or rewriting fails.
    original_condensed_query is never touched again after this node; it's
    what reformulate_query rewrites from on every retry (see its own
    docstring), while condensed_query is what each retry attempt mutates.
    """
    db = _config_get(config, "db")
    prior_messages = state.get("messages", [])
    if len(prior_messages) <= 1:
        return {
            "condensed_query": state["query"],
            "original_condensed_query": state["query"],
        }

    conversation = _condense_context(prior_messages[:-1])
    try:
        # The platform default Groq model/key, never the user's selected
        # model or BYOK credential -- condensing is a cheap, internal
        # rewrite step, not worth spending a BYOK provider's quota/cost
        # on, and must not fail the turn just because a credential is
        # missing (see resolve_platform_default's own docstring).
        resolved = await LLMClientService.resolve_platform_default(db)
    except Exception:
        # Not fatal here -- condensing is an optimization, not the actual
        # generation step. Skip it and use the raw query; `generate` still
        # resolves the user's real model/credential separately and will
        # surface any real problem there.
        return {
            "condensed_query": state["query"],
            "original_condensed_query": state["query"],
        }
    rewrite_prompt = (
        "Given the user's previous questions and the start of the last "
        "answer, rewrite the follow-up as a standalone question that names "
        "what it refers to. If it is already standalone -- or it is small "
        "talk, thanks or feedback rather than a question -- return it "
        "unchanged. Reply with ONLY the rewritten question.\n\n"
        f"{conversation}\n\nFollow-up: {state['query']}"
    )
    condensed = ""
    try:
        with usage_step("condense"):
            async for delta in LLMClientService.stream_generate(
                resolved,
                system_prompt="You rewrite follow-up questions to be standalone.",
                messages=[{"role": "user", "content": rewrite_prompt}],
            ):
                condensed += delta
    except Exception:
        # Rewriting only sharpens the search; a failure here (rate limit,
        # outage) must never fail the turn -- search with the raw query and
        # let the user's own model answer with the full history.
        logger.warning(
            "Condense failed; searching with the raw query | thread_id=%s",
            state.get("thread_id"),
            exc_info=True,
        )
        condensed = ""
    # The truncation note is for answers shown to people, never a query.
    final_query = condensed.removesuffix(TRUNCATION_NOTE).strip() or state["query"]
    return {
        "condensed_query": final_query,
        "original_condensed_query": final_query,
    }


def _as_documents(chunks: list) -> dict:
    """Chunks as LangSmith documents (page_content + metadata), so a traced
    search or rerank shows what it found."""
    docs = []
    for chunk in chunks:
        c = chunk if isinstance(chunk, dict) else vars(chunk)
        docs.append(
            {
                "page_content": c.get("content", ""),
                "metadata": {k: v for k, v in c.items() if k != "content"},
            }
        )
    return {"documents": docs}


@traceable(
    run_type="retriever",
    name="Hybrid search",
    process_inputs=lambda i: {
        "query": i.get("query"),
        "knowledge_type": i["scope"].knowledge_type,
        "top_k": i.get("top_k"),
    },
    process_outputs=_as_documents,
)
async def _traced_search(*, query: str, scope: KnowledgeScope, top_k: int) -> list:
    return await RetrievalService.retrieve(query=query, scope=scope, top_k=top_k)


@traceable(
    run_type="tool",
    name="Rerank",
    process_inputs=lambda i: {"query": i.get("query"), "top_k": i.get("top_k")},
    process_outputs=_as_documents,
)
async def _traced_rerank(query: str, candidates: list[dict], *, top_k: int) -> list:
    return await RerankerService.rerank(query, candidates, top_k=top_k)


async def hybrid_retrieve(state: AgentState, config: RunnableConfig) -> dict:
    tenant_id = uuid.UUID(state["tenant_id"]) if state.get("tenant_id") else None
    scope = KnowledgeScope(
        knowledge_type=state["knowledge_type"],
        user_id=uuid.UUID(state["user_id"])
        if state["knowledge_type"] == "personal"
        else None,
        tenant_id=tenant_id,
    )
    chunks = await _traced_search(
        query=state["condensed_query"],
        scope=scope,
        top_k=_RETRIEVAL_CANDIDATE_COUNT,
    )
    candidates = [
        {
            "chunk_id": c.chunk_id,
            "document_id": c.document_id,
            "document_name": c.document_name,
            "chunk_index": c.chunk_index,
            "content": c.content,
            "score": c.score,
        }
        for c in chunks
    ]
    reranked = await _traced_rerank(
        state["condensed_query"], candidates, top_k=_FINAL_CHUNK_COUNT
    )
    return {"retrieved_chunks": reranked}


def _top_rerank_score(chunks: list[dict]) -> float:
    if not chunks:
        return 0.0
    return max(chunk["score"] for chunk in chunks)


async def assess_retrieval_sufficiency(
    state: AgentState, config: RunnableConfig
) -> dict:
    """Decides whether this attempt's retrieved context is good enough to
    answer from -- the self-assessment point that decides whether the
    retrieval-reformulate loop should run again (see _route_after_
    sufficiency_check) or proceed to generation. "Good enough" is the top
    chunk's Cohere rerank score clearing RETRIEVAL_SUFFICIENCY_MIN_RERANK_
    SCORE; an empty chunk list is never sufficient.

    Also tracks best_retrieved_chunks across the retry loop: a later
    reformulated attempt is not guaranteed to score higher than an
    earlier one, so whichever attempt has the highest top score so far is
    kept here for generate()/build_citations() to use, rather than
    whatever the *last* attempt happened to retrieve.
    """
    chunks = state["retrieved_chunks"]
    top_score = _top_rerank_score(chunks)
    attempt_number = state.get("retrieval_attempts", 0) + 1
    sufficient = top_score >= RETRIEVAL_SUFFICIENCY_MIN_RERANK_SCORE

    best_chunks = state.get("best_retrieved_chunks") or []
    if not state.get("retrieval_attempts") or top_score > _top_rerank_score(
        best_chunks
    ):
        best_chunks = chunks

    logger.info(
        "Retrieval sufficiency check | attempt=%d top_score=%.3f sufficient=%s",
        attempt_number,
        top_score,
        sufficient,
    )

    return {
        "retrieval_sufficient": sufficient,
        "retrieval_attempts": attempt_number,
        "best_retrieved_chunks": best_chunks,
        "last_retrieval_top_score": top_score,
    }


def _route_after_sufficiency_check(state: AgentState) -> str:
    if state["retrieval_sufficient"]:
        return "generate"
    if state["retrieval_attempts"] >= MAX_RETRIEVAL_ATTEMPTS:
        return "generate"
    if state["last_retrieval_top_score"] < RETRIEVAL_SKIP_RETRY_BELOW:
        # Below even the much-lower "is there anything at all" floor --
        # the namespace almost certainly has nothing relevant, so
        # reformulating the same unanswerable query and retrying is very
        # unlikely to help. Spend generate()'s honest "nothing relevant
        # was found" response instead of a retry that would just burn a
        # reformulate_query LLM call for the same empty result.
        return "generate"
    return "reformulate_query"


async def reformulate_query(state: AgentState, config: RunnableConfig) -> dict:
    """Rewrites original_condensed_query (never condensed_query itself --
    see AgentState's own docstring on the two fields) with different
    phrasing/broader terms after an insufficient retrieval attempt, then
    loops back to hybrid_retrieve. Always rewriting from the same
    original standalone question, rather than from whatever the previous
    reformulation produced, keeps a second retry from compounding drift
    onto an already-once-reworded query. Only reached under
    MAX_RETRIEVAL_ATTEMPTS (see _route_after_sufficiency_check), so this
    never runs an unbounded number of times.
    """
    db = _config_get(config, "db")
    try:
        # The platform default Groq model/key -- see condense_query's own
        # comment on why these internal rewrite steps never use the
        # user's selected model/BYOK credential.
        resolved = await LLMClientService.resolve_platform_default(db)
    except Exception:
        # Not fatal -- reformulation is an optimization; retry with the
        # same query rather than erroring (generate still resolves the
        # user's real model/credential separately once the loop ends).
        return {}
    reformulate_prompt = (
        "The following search query did not retrieve enough relevant "
        "information to answer the question. Rewrite it with different "
        "phrasing or broader terms that might match more relevant "
        "content. Reply with ONLY the rewritten query.\n\n"
        f"Original query: {state['original_condensed_query']}"
    )
    reformulated = ""
    with usage_step("reformulate"):
        async for delta in LLMClientService.stream_generate(
            resolved,
            system_prompt="You rewrite search queries to improve retrieval.",
            messages=[{"role": "user", "content": reformulate_prompt}],
        ):
            reformulated += delta
    reformulated = reformulated.removesuffix(TRUNCATION_NOTE)
    return {
        "condensed_query": reformulated.strip() or state["original_condensed_query"]
    }


def _context_chunks(state: AgentState) -> list[dict]:
    """The subset of best_retrieved_chunks actually usable as generation
    context, in their original order -- below MIN_USABLE_RERANK_SCORE, a
    chunk is noise Pinecone/Cohere returned because *something* has to
    come back from a non-empty namespace, not a genuinely relevant match.

    Used by BOTH generate() (prompt numbering and the empty/no-context
    decision) and build_citations() (validating "[n]" markers against
    this same list's length) so a chunk's position here is the single
    source of truth for its citation_number in both places -- they can
    never drift apart into two different ideas of "chunk 2".
    """
    return [
        chunk
        for chunk in state["best_retrieved_chunks"]
        if chunk["score"] >= MIN_USABLE_RERANK_SCORE
    ]


def _role_and_content(message: object) -> tuple[str, str]:
    """("user" | "assistant", text) for a LangChain message (as restored
    from the checkpointer) or a plain {"role", "content"} dict."""
    if isinstance(message, dict):
        role = message.get("role", "user")
        content = message.get("content", "")
    else:
        role = getattr(message, "type", "human")
        content = getattr(message, "content", "")
    if not isinstance(content, str):
        content = str(content or "")
    return ("assistant" if role in ("ai", "assistant") else "user"), content


def _component_hint(component: object) -> str:
    """One component as a short phrase, e.g. 'calculator "BMR" (inputs:
    Weight, Height; results: BMR, TDEE)'."""
    if not isinstance(component, dict):
        return "component"

    def labels(items: object, key: str = "label", limit: int = 5) -> str:
        names = [
            str(item.get(key))
            for item in (items if isinstance(items, list) else [])
            if isinstance(item, dict) and item.get(key)
        ]
        more = "…" if len(names) > limit else ""
        return ", ".join(names[:limit]) + more

    kind = str(component.get("type") or "view").replace("_", " ")
    title = component.get("title")
    phrase = f'{kind} "{title}"' if title else kind
    details: list[str] = []
    if component.get("inputs") is not None:
        details.append(f"inputs: {labels(component.get('inputs'))}")
    if component.get("outputs") is not None:
        details.append(f"results: {labels(component.get('outputs'))}")
    if isinstance(component.get("series"), list):
        details.append(f"series: {labels(component.get('series'), 'name')}")
    if isinstance(component.get("columns"), list):
        details.append(
            "columns: " + ", ".join(str(c) for c in component["columns"][:5])
        )
    details = [d for d in details if not d.endswith(": ")]
    return phrase + (f" ({'; '.join(details)})" if details else "")


def _interactive_hint(block: str) -> str:
    """The short note an interactive block is replaced with in history."""
    try:
        data = _load_lenient_json(block)
    except ValueError:
        return "[Interactive view shown to the user]"
    components = data.get("components") if isinstance(data, dict) else data
    if isinstance(data, dict) and components is None:
        components = [data]
    if not isinstance(components, list) or not components:
        return "[Interactive view shown to the user]"
    return (
        "[Interactive view shown to the user: "
        + "; ".join(_component_hint(c) for c in components[:6])
        + "]"
    )


def strip_interactive_blocks(text: str) -> str:
    """Replaces each interactive (```trench-ui, or interactive-shaped
    ```json) block with a one-line hint of what it showed. The model still
    knows e.g. a BMR calculator was given -- so "change my weight to 65"
    works -- without resending thousands of tokens of JSON every turn."""

    def replace(match: re.Match) -> str:
        tag, block = match.group(1), match.group(2)
        if tag == "json":
            try:
                data = _load_lenient_json(block)
            except ValueError:
                return match.group(0)
            if not (
                isinstance(data, dict) and isinstance(data.get("components"), list)
            ):
                return match.group(0)  # an ordinary JSON code block
        return _interactive_hint(block)

    return _HISTORY_BLOCK_RE.sub(replace, text)


def _to_provider_message(message: object) -> dict[str, str]:
    """Converts a history message into the plain {"role", "content"} shape
    LLMClientService.stream_generate expects, provider-agnostically, with
    interactive blocks in past answers reduced to a short hint."""
    role, content = _role_and_content(message)
    if role == "assistant":
        content = strip_interactive_blocks(content)
    return {"role": role, "content": content}


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _completed_turns(messages: list) -> int:
    """Question/answer exchanges so far (user messages in the history)."""
    return sum(1 for m in messages if _role_and_content(m)[0] == "user")


def _summary_turns_text(messages: list) -> str:
    """The new turns as the summarizer sees them: interactive blocks reduced
    to hints and each message capped, so 5 turns stay a few thousand
    tokens even when the answers were long."""
    lines = []
    for message in messages:
        role, content = _role_and_content(message)
        if not content.strip():
            continue
        if role == "assistant":
            text = _shorten(strip_interactive_blocks(content), SUMMARY_ANSWER_CHARS)
            lines.append(f"Assistant: {text}")
        else:
            lines.append(f"User: {_shorten(content, SUMMARY_QUESTION_CHARS)}")
    return "\n".join(lines)


def _history_window(state: AgentState, prior: list) -> list:
    """The past messages generate() sends in full.

    Without a summary: the last MAX_HISTORY_MESSAGES. With one: only what
    the summary doesn't cover yet -- summarized exchanges aren't resent --
    but always at least the most recent exchange, so right after a summary
    update a follow-up like "the second one" still has the exact previous
    answer. Capped at MAX_HISTORY_MESSAGES either way, so a failed summary
    update can't make the request grow without bound."""
    covered = state.get("summary_message_count") or 0
    if not (state.get("conversation_summary") or "").strip() or covered <= 0:
        return prior[-MAX_HISTORY_MESSAGES:]
    start = min(covered, len(prior))
    last_question = max(
        (i for i, m in enumerate(prior) if _role_and_content(m)[0] == "user"),
        default=start,
    )
    return prior[min(start, last_question) :][-MAX_HISTORY_MESSAGES:]


def _with_summary(history: list[dict[str, str]], summary: str) -> list[dict[str, str]]:
    """Puts the conversation memory ahead of the history window. It's
    merged into the first user message rather than added as its own
    message, so roles still alternate for providers that require it."""
    note = (
        "Summary of the earlier conversation (older messages are not shown "
        f"below):\n{summary}"
    )
    if history and history[0]["role"] == "user":
        first = history[0]
        return [
            {"role": "user", "content": f"{note}\n\n---\n\n{first['content']}"},
            *history[1:],
        ]
    return [{"role": "user", "content": note}, *history]


async def summarize_history(state: AgentState, config: RunnableConfig) -> dict:
    """Refreshes the rolling conversation summary after every
    SUMMARY_EVERY_TURNS exchanges. Runs after persist, so the user already
    has their answer; best-effort -- any failure leaves the previous
    summary in place and never affects the turn.

    "Due" means at least SUMMARY_EVERY_TURNS exchanges since the last
    summary (normally exactly the 5th, 10th, 15th...), so a missed update
    -- e.g. the next question arrived before this one finished -- is
    simply made on the following turn."""
    if state.get("access_denied"):
        return {}
    messages = state.get("messages", [])
    covered = state.get("summary_message_count") or 0
    if covered > len(messages):
        covered = 0  # history shorter than recorded (shouldn't happen): rebuild
    turns = _completed_turns(messages)
    if turns < SUMMARY_EVERY_TURNS or (
        turns - _completed_turns(messages[:covered]) < SUMMARY_EVERY_TURNS
    ):
        return {}

    new_turns = _summary_turns_text(messages[covered:])
    if not new_turns:
        return {}
    previous = (state.get("conversation_summary") or "").strip() or "(none yet)"
    prompt = _SUMMARY_INSTRUCTIONS.format(previous=previous, turns=new_turns)
    try:
        resolved = await LLMClientService.resolve_platform_default(
            _config_get(config, "db")
        )
        summary = ""
        with usage_step("summary"):
            async for delta in LLMClientService.stream_generate(
                resolved,
                system_prompt=_SUMMARY_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
            ):
                summary += delta
    except Exception:
        logger.warning(
            "Conversation summary failed; keeping the previous one | thread_id=%s",
            state.get("thread_id"),
            exc_info=True,
        )
        return {}
    summary = summary.removesuffix(TRUNCATION_NOTE).strip()
    if not summary:
        return {}
    logger.info(
        "Conversation summary updated | thread_id=%s turns=%d chars=%d",
        state.get("thread_id"),
        turns,
        len(summary),
    )
    return {"conversation_summary": summary, "summary_message_count": len(messages)}


def _condense_context(prior_messages: list) -> str:
    """The rewrite step's view of the conversation: the user's last few
    questions and the start of the last answer (interactive blocks reduced
    to hints) -- a few hundred tokens however long the thread is."""
    pairs = [_role_and_content(m) for m in prior_messages]
    questions = [c for role, c in pairs if role == "user" and c.strip()]
    questions = questions[-CONDENSE_QUESTION_COUNT:]
    last_answer = next(
        (c for role, c in reversed(pairs) if role == "assistant" and c.strip()), ""
    )
    lines = ["Previous questions:"]
    lines += [
        f"{i}. {_shorten(q, CONDENSE_QUESTION_CHARS)}"
        for i, q in enumerate(questions, start=1)
    ]
    if last_answer:
        answer = _shorten(strip_interactive_blocks(last_answer), CONDENSE_ANSWER_CHARS)
        lines.append(f"Last answer (start): {answer}")
    return "\n".join(lines)


async def generate(state: AgentState, config: RunnableConfig) -> dict:
    """Generates the assistant's reply from the retrieved context *and* the
    full prior conversation (every earlier turn in `state["messages"]"),
    not just this turn's raw query in isolation -- this is what makes the
    agent genuinely conversational: a short follow-up like "continue" or
    "what about the second point" is meaningless without the turns before
    it, and previously only the bare current-turn query was ever sent to
    the model, discarding history entirely regardless of interruption.

    The assistant's own reply is written back into `messages` (returned
    here, merged by the `add_messages` reducer) so the *next* turn's
    history includes what was actually said, not just what was asked --
    without this, conversational memory would stay permanently one-sided
    (user turns only) no matter how many turns accumulate.
    """
    db = _config_get(config, "db")
    user = _config_get(config, "user")
    stream_id = state["stream_id"]

    scope_label, scope_note = _KNOWLEDGE_SCOPE_PROMPTS[state["knowledge_type"]]
    context_chunks = _context_chunks(state)
    # What the model sees as this turn's user message. In the normal case
    # it also carries the retrieved passages: the system prompt stays the
    # same every turn, so system prompt + history form a stable prefix
    # that providers can cache. Only this request sees the wrapped form --
    # the stored history keeps the raw query.
    current_message = state["query"]
    if is_small_talk(state["query"]):
        # Routed here without a search (see _route_after_access_check).
        prompt_case = "small_talk"
        system_prompt = _SMALL_TALK_SYSTEM_PROMPT
        context_chunks = []
    elif state["knowledge_base_empty"]:
        prompt_case = "empty_kb"
        system_prompt = _EMPTY_KNOWLEDGE_BASE_SYSTEM_PROMPT.format(
            knowledge_scope_label=scope_label,
            empty_scope_suggestion=_EMPTY_SCOPE_SUGGESTIONS[state["knowledge_type"]],
        )
    elif not context_chunks:
        prompt_case = "no_context"
        system_prompt = _NO_RELEVANT_CONTEXT_SYSTEM_PROMPT.format(
            knowledge_scope_label=scope_label
        )
    else:
        prompt_case = "normal"
        context = "\n\n".join(
            f"[{i + 1}] (from {chunk['document_name']}) {chunk['content']}"
            for i, chunk in enumerate(context_chunks)
        )
        system_prompt = (
            _BASE_SYSTEM_PROMPT.format(
                knowledge_scope_label=scope_label,
                knowledge_scope_note=scope_note,
            )
            + _ANSWER_FORMATTING_RULES
        )
        current_message = f"Context:\n{context}\n\nQuestion: {state['query']}"
        # Models routinely drift back to ASCII art or numbered lists by the
        # time they answer -- a short reminder AFTER the context, only when
        # the user actually asked for a diagram, is what makes them follow
        # rule 7.
        if _DIAGRAM_REQUEST.search(state["query"]):
            current_message += _DIAGRAM_FORMAT_REMINDER
    logger.info(
        "Generate | prompt_case=%s context_chunks=%d",
        prompt_case,
        len(context_chunks),
    )

    # Every message so far is `state["messages"]` up to (but not
    # including) the current turn's own raw query, which `initial_state`
    # always appends last -- see ChatService._run_generation. Windowed to
    # the last MAX_HISTORY_MESSAGES so an unbounded thread doesn't keep
    # growing this turn's token cost/latency without bound; the full
    # history is still what's persisted (see ChatHistory/Thread), only
    # what's sent to the model here is capped.
    prior = state["messages"][:-1]
    history = [_to_provider_message(m) for m in _history_window(state, prior)]
    summary = (state.get("conversation_summary") or "").strip()
    if summary:
        history = _with_summary(history, summary)
    conversation = [*history, {"role": "user", "content": current_message}]

    try:
        resolved = await LLMClientService.resolve_for_knowledge(
            db,
            user,
            knowledge_type=state["knowledge_type"],
            tenant_id=uuid.UUID(state["tenant_id"]) if state.get("tenant_id") else None,
        )
    except LLMClientService.MissingCredentialError as exc:
        reason = str(exc)
        stream_manager.append_chunk(stream_id, {"type": "error", "content": reason})
        return {
            "response": reason,
            "citations": [],
            "messages": [{"role": "assistant", "content": reason}],
        }
    full_text = ""
    with usage_step("generate"):
        async for delta in LLMClientService.stream_generate(
            resolved,
            system_prompt=system_prompt,
            messages=conversation,
        ):
            full_text += delta
            stream_manager.append_chunk(stream_id, {"type": "token", "content": delta})

    return {
        "response": full_text,
        "messages": [{"role": "assistant", "content": full_text}],
    }


async def check_output_guardrail(state: AgentState, config: RunnableConfig) -> dict:
    """On by default for every turn -- redacts any
    credential-shaped substring from the generated response before it's
    persisted or included in the stream's final "done" event.

    Known limitation, not silently hidden: `generate` already streams
    each token live as it's produced (see its own `stream_manager.
    append_chunk(..., {"type": "token", ...})` calls), so this guardrail
    cannot retroactively un-stream tokens the client already received --
    it protects the persisted ChatHistory record and the final "done"
    event's content, which is real, worthwhile defense-in-depth, just not
    a guarantee against a leak having been visible transiently during
    streaming. Closing that fully
    would mean buffering the entire response before streaming any of it,
    which trades away streaming itself -- flagged here rather than
    silently implemented as a stronger guarantee than it actually is.
    """
    sanitized, flags = GuardrailService.check_output(state["response"])
    return {"response": sanitized, "guardrail_flags": flags}


# Matches both the instructed ASCII "[n]" and the full-width/CJK "【n】"
# variant as a defensive fallback -- despite _BASE_SYSTEM_PROMPT explicitly
# requiring ASCII brackets and forbidding full-width ones, models have been
# observed to drift into "【1】" anyway. The frontend's own linkifyCitations
# already treats both as valid (see trench_frontend/src/lib/citation-links.
# ts); matching only ASCII here would silently return citations=[] for a
# response that used full-width markers, even though the model did cite
# real chunks -- which also hides the "N sources" panel entirely, since
# that's driven by this same citations list, not by scanning the text.
_CITATION_MARKER_RE = re.compile(r"\[(\d+)\]|【(\d+)】")
# ```json too: smaller models sometimes use the wrong tag, and the frontend
# still renders those as interactive views (see looksLikeInteractiveJson).
_INTERACTIVE_BLOCK_RE = re.compile(r"```(trench-ui|json)[^\n]*\n(.*?)```", re.DOTALL)


def _repair_json(source: str) -> str:
    """Drops // and /* */ comments and trailing commas outside strings --
    common slips in smaller models' JSON. Mirrors the frontend's
    repairJson so citations match what's rendered."""
    out: list[str] = []
    i, in_string = 0, False
    while i < len(source):
        ch = source[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < len(source):
                out.append(source[i + 1])
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            out.append(ch)
        elif source.startswith("//", i):
            end = source.find("\n", i)
            i = len(source) if end == -1 else end
            continue
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = len(source) if end == -1 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


# Like _INTERACTIVE_BLOCK_RE, but also matches a block left unclosed at the
# end of an answer that was interrupted mid-stream.
_HISTORY_BLOCK_RE = re.compile(r"```(trench-ui|json)[^\n]*\n(.*?)(?:```|\Z)", re.DOTALL)


def _load_lenient_json(source: str):
    try:
        return json.loads(source)
    except ValueError:
        return json.loads(_repair_json(source))


def _interactive_block_citations(response: str) -> set[int]:
    """Passage numbers cited by `"cite": [...]` arrays inside ```trench-ui
    blocks (whose JSON keeps [n] markers out of its text). A block that
    isn't valid JSON even after repair contributes nothing -- the frontend
    shows it as code."""
    numbers: set[int] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            cite = node.get("cite")
            if isinstance(cite, list):
                numbers.update(
                    n for n in cite if isinstance(n, int) and not isinstance(n, bool)
                )
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for tag, block in _INTERACTIVE_BLOCK_RE.findall(response):
        try:
            data = _load_lenient_json(block)
        except ValueError:
            continue
        # A plain ```json block only counts if it has the interactive shape.
        if tag == "json" and not (
            isinstance(data, dict) and isinstance(data.get("components"), list)
        ):
            continue
        walk(data)
    return numbers


async def build_citations(state: AgentState, config: RunnableConfig) -> dict:
    """Keeps only the retrieved chunks the model actually cited in its
    response, by reading the "[n]"/"【n】" markers back out of the generated
    text -- replaces blindly echoing back every retrieved chunk regardless
    of whether the model used it.

    Each surviving chunk keeps a `citation_number` equal to its 1-based
    position in `_context_chunks(state)` -- the exact same filtered,
    ordered list generate() builds its numbered prompt from (see
    _context_chunks's own docstring for why both read the same helper
    rather than each filtering independently), and the same number the
    regex here pulls back out of the response. A marker outside that
    range (the model hallucinated a citation number nothing was ever put
    at) is dropped rather than raising or guessing which chunk it meant;
    a duplicate marker keeps only one citation. The frontend's citation
    markers must match by this number, never by position in the returned
    list.
    """
    chunks = _context_chunks(state)
    if not chunks:
        return {"citations": []}

    cited_numbers = {
        int(ascii_digits or fullwidth_digits)
        for ascii_digits, fullwidth_digits in _CITATION_MARKER_RE.findall(
            state["response"]
        )
    } | _interactive_block_citations(state["response"])
    valid_numbers = sorted(n for n in cited_numbers if 1 <= n <= len(chunks))

    return {
        "citations": [{**chunks[n - 1], "citation_number": n} for n in valid_numbers]
    }


async def persist(state: AgentState, config: RunnableConfig) -> dict:
    db = _config_get(config, "db")
    assistant_message_id = uuid.UUID(_config_get(config, "assistant_message_id"))

    assistant_message = await db.get(ChatHistory, assistant_message_id)
    assistant_message.content = state["response"]
    assistant_message.chunks = state.get("citations", [])
    assistant_message.status = "failed" if state["access_denied"] else "completed"
    await db.commit()

    stream_manager.append_chunk(
        state["stream_id"],
        {
            "type": "done",
            "content": state["response"],
            "citations": state.get("citations", []),
        },
    )
    stream_manager.finish(state["stream_id"])
    return {}


def build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("load_thread_state", load_thread_state)
    graph.add_node("validate_knowledge_access", validate_knowledge_access)
    graph.add_node("access_denied", access_denied_node)
    graph.add_node("condense_query", condense_query)
    graph.add_node("hybrid_retrieve", hybrid_retrieve)
    graph.add_node("assess_retrieval_sufficiency", assess_retrieval_sufficiency)
    graph.add_node("reformulate_query", reformulate_query)
    graph.add_node("generate", generate)
    graph.add_node("check_output_guardrail", check_output_guardrail)
    graph.add_node("build_citations", build_citations)
    graph.add_node("persist", persist)
    graph.add_node("summarize_history", summarize_history)

    graph.add_edge(START, "load_thread_state")
    graph.add_edge("load_thread_state", "validate_knowledge_access")
    graph.add_conditional_edges(
        "validate_knowledge_access",
        _route_after_access_check,
        {
            "access_denied": "access_denied",
            "condense_query": "condense_query",
            "generate": "generate",
        },
    )
    graph.add_edge("access_denied", "persist")
    graph.add_edge("condense_query", "hybrid_retrieve")
    graph.add_edge("hybrid_retrieve", "assess_retrieval_sufficiency")
    graph.add_conditional_edges(
        "assess_retrieval_sufficiency",
        _route_after_sufficiency_check,
        {"generate": "generate", "reformulate_query": "reformulate_query"},
    )
    graph.add_edge("reformulate_query", "hybrid_retrieve")
    graph.add_edge("generate", "check_output_guardrail")
    graph.add_edge("check_output_guardrail", "build_citations")
    graph.add_edge("build_citations", "persist")
    # After persist: the user already has the answer, so refreshing the
    # conversation memory never delays a reply.
    graph.add_edge("persist", "summarize_history")
    graph.add_edge("summarize_history", END)
    return graph


# A module-level, uncompiled StateGraph instance -- what `langgraph dev`
# (see langgraph.json) imports directly to render/inspect the workflow.
# It's the exact same topology ChatService compiles (with our own Postgres
# checkpointer) for real requests; the CLI compiles this one itself, with
# its own local dev-only persistence, purely for visualization/inspection
# (see `_config_get`'s docstring for why a manual Studio run can't fully
# execute a turn end-to-end).
graph = build_graph()
