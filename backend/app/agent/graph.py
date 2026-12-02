import json
import re
import operator
from typing import Annotated, List, Dict, Optional, TypedDict
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

from .state import DocumentGraphState
from .prompts import SYSTEM_PROMPTS
from ..services.inference import inference_engine

# --- Node Implementations ---

def _parse_page_outline(raw_output: str, user_req: str) -> List[Dict]:
    """Parse JSON page outline from Architect LLM output, with a clean fallback."""
    try:
        match = re.search(r"\[.*\]", raw_output, re.DOTALL)
        if match:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list) and len(parsed) > 0:
                pages = []
                for i, item in enumerate(parsed[:4], start=1):
                    if isinstance(item, dict) and item.get("title"):
                        pages.append({
                            "title": str(item["title"]),
                            "topics": str(item.get("topics", "")),
                            "content": "",
                            "status": "pending",
                            "version": 0,
                            "critique": None,
                        })
                if pages:
                    return pages
    except Exception as e:
        print(f"--- Architect JSON parse fallback ({e}) ---")

    is_nda = any(k in user_req.lower() for k in ("nda", "non-disclosure", "confidential"))
    if is_nda:
        fallback = [
            ("Page 1: Parties, Definitions & Confidential Information", "Identify parties, effective date, purpose, and define Confidential Information and exclusions."),
            ("Page 2: Obligations, Term, Remedies & Signatures", "Standard of care, permitted disclosures, term/survival, return of materials, governing law, and signature blocks."),
        ]
    else:
        fallback = [
            ("Page 1: Executive Summary, Purpose & Scope", "Document purpose, background, key definitions, and core scope/deliverables."),
            ("Page 2: Terms, Compliance, Risk & Approvals", "Operational framework, obligations, compliance/risk terms, and sign-off/approvals."),
        ]

    return [
        {"title": title, "topics": topics, "content": "", "status": "pending", "version": 0, "critique": None}
        for title, topics in fallback
    ]


def plan_blueprint(state: DocumentGraphState):
    print("--- NODE: Architect (Planning Page-by-Page Blueprint) ---")
    user_req = state.get("global_instructions", "Create a professional corporate document.")

    blueprint_raw = inference_engine.generate(
        system_prompt=SYSTEM_PROMPTS["architect"],
        user_prompt=f"Plan a page-by-page outline (2 to 4 pages) for: {user_req}",
        mode="architect",
    )
    print(f"--- Architect Raw Output: {blueprint_raw[:160]}... ---")

    blueprint = _parse_page_outline(blueprint_raw, user_req)
    print(f"--- Planned {len(blueprint)} pages: {[p['title'] for p in blueprint]} ---")

    return {
        "blueprint": blueprint,
        "current_section_index": 0,
        "retry_count": 0,
        "staged_paragraph": None,
    }

def draft_paragraph(state: DocumentGraphState):
    idx = state["current_section_index"]
    page = state["blueprint"][idx]
    topics = page.get("topics", "")
    print(f"--- NODE: Drafter (Drafting {page['title']}) ---")

    context = (
        f"User Request & Styling Instructions: {state.get('global_instructions', '')}\n"
        f"Current Page ({idx + 1} of {len(state['blueprint'])}): {page['title']}\n"
        f"Planned Topics for This Page: {topics}"
    )
    if state.get("full_text"):
        context += f"\nPrevious Page Context (maintain continuity): {state['full_text'][-600:]}"

    drafted_content = inference_engine.generate(
        system_prompt=SYSTEM_PROMPTS["drafter"],
        user_prompt=(
            f"Write the complete content for '{page['title']}' as clean Markdown. "
            f"Follow any styling/formatting instructions in the user request.\n\n{context}"
        ),
        mode="drafter",
    )

    new_blueprint = list(state["blueprint"])
    new_blueprint[idx] = {
        **page,
        "content": drafted_content,
        "status": "reviewing",
        "version": page["version"] + 1,
    }

    formatted_page = f"\n\n## {page['title']}\n\n{drafted_content}"

    return {
        "blueprint": new_blueprint,
        "staged_paragraph": formatted_page,
        "full_text": formatted_page,
    }

def critic_audit(state: DocumentGraphState):
    idx = state["current_section_index"]
    section = state["blueprint"][idx]
    print(f"--- NODE: Critic (Auditing {section['title']}) ---")

    critique = inference_engine.generate(
        system_prompt=SYSTEM_PROMPTS['critic'],
        user_prompt=f"Audit this section draft for corporate tone and precision:\n\n{section['content']}",
        mode="critic"
    )

    is_pass = "PASS" in critique.upper() or len(critique) < 30 or "no issues" in critique.lower()

    if is_pass:
        new_status = "approved"
    else:
        new_status = "failed"

    new_blueprint = list(state["blueprint"])
    new_blueprint[idx] = {
        **section,
        "status": new_status,
        "critique": critique
    }

    return {
        "blueprint": new_blueprint,
        "retry_count": state["retry_count"] if is_pass else state["retry_count"] + 1
    }

def refine_paragraph(state: DocumentGraphState):
    idx = state["current_section_index"]
    section = state["blueprint"][idx]
    print(f"--- NODE: Refiner (Refining {section['title']}) ---")

    refined_content = inference_engine.generate(
        system_prompt=SYSTEM_PROMPTS['refiner'],
        user_prompt=f"Draft: {section['content']}\nCritique: {section['critique']}\nRefine this draft to address all feedback.",
        mode="default"
    )

    new_blueprint = list(state["blueprint"])
    new_blueprint[idx] = {
        **section,
        "content": refined_content,
        "status": "reviewing",
        "version": section["version"] + 1
    }

    formatted_paragraph = f"\n\n### {section['title']}\n{refined_content}"

    return {
        "blueprint": new_blueprint,
        "staged_paragraph": formatted_paragraph
    }

def should_continue(state: DocumentGraphState):
    idx = state["current_section_index"]
    section = state["blueprint"][idx]

    if section["status"] == "approved" or state["retry_count"] >= 2:
        if idx + 1 < len(state["blueprint"]):
            return "advance"
        return "end"

    return "refine"

def next_section_logic(state: DocumentGraphState):
    print("--- NODE: Advance (Advancing to Next Section) ---")
    return {
        "current_section_index": state["current_section_index"] + 1,
        "retry_count": 0,
        "staged_paragraph": None
    }

def build_workflow():
    workflow = StateGraph(DocumentGraphState)

    workflow.add_node("architect", plan_blueprint)
    workflow.add_node("drafter", draft_paragraph)
    workflow.add_node("critic", critic_audit)
    workflow.add_node("refiner", refine_paragraph)
    workflow.add_node("advance", next_section_logic)

    workflow.set_entry_point("architect")
    workflow.add_edge("architect", "drafter")
    workflow.add_edge("drafter", "critic")

    workflow.add_conditional_edges(
        "critic",
        should_continue,
        {
            "refine": "refiner",
            "advance": "advance",
            "end": END
        }
    )

    workflow.add_edge("refiner", "critic")
    workflow.add_edge("advance", "drafter")

    return workflow

# Shared memory checkpointer for persistence across streaming and approvals
memory = MemorySaver()

# Automatic agent: continuous, autonomous execution across all sections
document_agent_auto = build_workflow().compile(checkpointer=memory)

# Manual agent: pauses before advance so human reviews and approves each paragraph
document_agent_manual = build_workflow().compile(checkpointer=memory, interrupt_before=["advance"])

# Default reference
document_agent = document_agent_auto

def get_document_agent(mode: str = "automatic"):
    if mode == "manual":
        return document_agent_manual
    return document_agent_auto
