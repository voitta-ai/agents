"""Slack-draft action: draft from grounding on approval, post it for a human to use (issue #76).

The drafter (framework/drafter.py) normally runs at post time, under every
lead. Some drafts should cost a model call only when someone asks for one --
a job application, say, which is long and wanted for a few leads a week. This
step runs the same grounded drafter when the proposal is approved and posts
the result to Slack, where a person reads it, edits it and uses it by hand.
Nothing is submitted anywhere: the output of this step is a message.

    {"type": "slack-draft",
     "bot_token_env": "SOME_BOT_TOKEN",
     "channel_id": "C0123456789",
     "title": "Draft application: {title}",
     "drafter": {"prompt": "...", "fields": {...}, "grounding": ["..."]},
     "verbatim": [{"label": "Disclosure (include or omit: your call)",
                   "text": "..."}]}

Config keys:

    drafter   a drafter block, the same shape the slack destination takes:
              `prompt`, `fields`, `grounding` (read at build time, so a missing
              file fails `agent approvals` at startup rather than on a click),
              optional `max_grounding_chars`, `system`, `llm`.
    title     the message's first line, templated against the payload. Default
              "Draft: {title}". The payload's `url` follows it on its own line.
    verbatim  optional list of `{label, text}`, appended after the drafted
              fields exactly as written. For text that must never be
              paraphrased (a disclosure, a fixed sign-off): it does not go
              through the model, so the model cannot reword it, and showing it
              apart from the draft leaves including it a human decision.

The signal comes from the proposal's payload, as the approval destination's
signal mode records it (issue #65): `text`, `url`, `score`, `reasons`, `meta`.

This step needs the proposal to authorize drafting, and fails without a model
call when it does not. The approval destination records the decision on every
proposal it stores, from the routing that produced the lead: a source whose
route sets `draft: false` may not carry an AI-written draft
(voitta-ai/agents#161), typically because the site's terms require that posts
and replies be the member's own, bot or AI agent, supervised or not.

The authorization is read from the step context, not from the payload. The
approvals executor merges each step's result into the payload the next step
sees, so a `command` step returning a `draft_allowed` of its own would
otherwise lift the ban; nothing a step returns reaches the context.

A grant is required rather than a refusal being rejected, because the two ways
a decision can be missing are not distinguishable from here and one of them is
a proposal stored before any of this existed. Such a proposal is refused and
says so, which is the safe direction. The refusal does not tell the operator to
re-run the agent: the lead was marked seen when the proposal was stored, so a
normal run skips it and reissues nothing. It names the lead's url, so the draft
can be written by hand, and says that reissuing means dropping that id from the
workspace's `state/seen.json` first.

What the grant covers is the proposal, not the text that reaches the model. A
preceding step may return `text`, `url` or `meta` of its own, and the executor
merges them into what this step drafts from -- which is what makes a step that
fetches the full post worth configuring. A step that replaces the lead
*outright* therefore drafts the replacement under the original lead's grant.
That is left as it is deliberately: a `command` step is operator-written code
running with the agent's own authority, and an operator able to add one is the
same principal who sets `draft: false` in the first place, so pinning this step
to the originally authorized fields would buy nothing and would break the
enrichment the step sequence exists for.

Failing is right where skipping is not: the step was configured deliberately,
the configuration contradicts the routing, and an operator who clicked a draft
button needs to be told why nothing came rather than left waiting. The
approvals pass reports it in the channel.

A draft that fails fails the step, unlike at post time. There the lead is the
thing worth keeping, so a missing draft is a note under it; here the draft is
the whole job, and a click that produced nothing must say so. The approvals
pass reports the failure in the channel.

Returns `{"drafted": <field names, comma-separated>}`.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from framework.drafter import drafter_inputs, drafter_with_llm
from framework.interfaces import Action, ScoredSignal, Signal
from framework.registry import register_action
from framework.slack import SlackTransport, post_message, transport_from_config
from framework.templating import render_template

_LABEL = "slack-draft action"


class SlackDraftAction:
    def __init__(
        self,
        transport: SlackTransport,
        block: dict,
        inputs: dict[str, Any],
        title: str,
        verbatim: list[dict[str, str]],
        timeout: int = 30,
    ):
        self._transport = transport
        self._block = block
        self._inputs = inputs
        self._title = title
        self._verbatim = verbatim
        self._timeout = timeout

    def execute(self, payload: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        # Before the model call, and before anything is posted: this is the
        # second half of the per-route draft veto, and the half that runs on a
        # click rather than in a sweep.
        allowed = context.get("draft_allowed")
        if allowed is False:
            raise RuntimeError(
                f"{_LABEL}: this lead's source is configured not to carry an "
                f"AI-written draft (a 'draft: false' route in the slack "
                f"destination), so no draft was generated. Either drop this "
                f"action for these leads or allow drafting for that source."
            )
        if allowed is not True:
            raise RuntimeError(
                f"{_LABEL}: this proposal records no drafting decision, so it "
                f"was stored before per-route drafting existed and nothing here "
                f"knows whether its source may carry an AI-written draft. "
                f"Write this one by hand if its source allows it: "
                f"{payload.get('url') or '(no url recorded)'}. Re-running the "
                f"agent will not reissue it -- the lead was marked seen when "
                f"this proposal was stored -- so reissuing it means dropping "
                f"that id from the workspace's state/seen.json first."
            )
        workspace = context.get("workspace")
        root = Path(workspace).parent if workspace else None
        drafter = drafter_with_llm(self._block, self._inputs, _LABEL, workspace, root)
        meta = payload.get("meta")
        signal = Signal(
            id=str((meta or {}).get("id") or payload.get("url") or ""),
            text=str(payload.get("text") or ""),
            url=str(payload.get("url") or ""),
            source="proposal",
            meta=meta if isinstance(meta, dict) else {},
        )
        reasons = payload.get("reasons")
        scored = ScoredSignal(
            signal=signal,
            score=int(payload.get("score") or 0),
            reasons=list(reasons) if isinstance(reasons, list) else [],
        )
        drafted = drafter.draft(scored)

        parts = [f"**{render_template(self._title, payload)}**"]
        if signal.url:
            parts[0] += f"\n{signal.url}"
        for name, value in drafted.items():
            parts.append(f"*{name.replace('_', ' ')}*\n{value}")
        for item in self._verbatim:
            parts.append(f"*{item['label']}*\n{item['text']}")
        post_message(self._transport, "\n\n".join(parts), timeout=self._timeout)
        retval = {"drafted": ", ".join(drafted)}
        return retval


def _verbatim(cfg: dict) -> list[dict[str, str]]:
    items = cfg.get("verbatim") or []
    if not isinstance(items, list):
        raise RuntimeError(f"{_LABEL}: 'verbatim' must be a list of {{label, text}}")
    for item in items:
        if not (
            isinstance(item, dict)
            and isinstance(item.get("label"), str) and item["label"].strip()
            and isinstance(item.get("text"), str) and item["text"].strip()
        ):
            raise RuntimeError(f"{_LABEL}: every 'verbatim' entry needs a non-empty 'label' and 'text'")
    retval = [{"label": i["label"], "text": i["text"]} for i in items]
    return retval


@register_action("slack-draft")
def build(cfg: dict) -> Action:
    timeout = int(cfg.get("timeout", 30))
    transport = transport_from_config(cfg, _LABEL, timeout)
    block = cfg.get("drafter")
    if not isinstance(block, dict):
        raise RuntimeError(f"{_LABEL} needs a 'drafter' block")
    retval = SlackDraftAction(
        transport=transport,
        block=block,
        inputs=drafter_inputs(block, _LABEL),
        title=str(cfg.get("title") or "Draft: {title}"),
        verbatim=_verbatim(cfg),
        timeout=timeout,
    )
    return retval
