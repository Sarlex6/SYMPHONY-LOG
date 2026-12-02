"""Angela's interface to the role management system.

    User -> Angela -> proposed action -> Role Manager authorization -> execution

ANGELA IS AN INTERFACE, NOT AN AUTHORITY.

Concretely, that is enforced structurally rather than by instruction:

  * `execute()` takes `actor_discord_id` from the Discord message author, which
    the caller reads off `message.author.id`. The model never supplies it, and
    there is no parameter through which it could.
  * The proposed action carries an action name and arguments — nothing else. It
    has no field for a rank, a category, a permission or an override, so a model
    that decides someone is a high rank has nowhere to put that opinion.
  * Execution calls the same RoleManagerService methods the slash commands call,
    which run the same permissions.check(). An Angela-originated request and a
    typed slash command are judged by the same rules.
  * On top of that, ANGELA_ACTIONS decides who may have her act at all. It only
    narrows: passing it never grants an action the member could not run as a
    slash command.

Angela's remaining job is conversational: work out what the user meant, ask when
it is unclear, and explain the outcome in her own voice.
"""

import json
import re
from logutil import debug

from roles import config as roles_config
from roles.models import ActionContext, ActionOrigin, ActionResult, ActionStatus
from roles.service import service

# ── Action catalogue ─────────────────────────────────────────────────────────
# The complete set of things Angela may propose. Anything not listed here cannot
# be reached through her, no matter what the model emits.

ACTION_SPECS = {
    "register": {
        "description": "Register the requesting user in PERSONNEL. Only ever acts on the requester.",
        "args": {},
        "self_only": True,
    },
    "set_timezone": {
        "description": "Set a timezone. Omit 'user' to mean the requester.",
        "args": {"timezone": "UTC offset, e.g. UTC+1, UTC-5 or UTC+5:30", "user": "optional Discord user ID"},
        "self_only": False,
    },
    "set_rank": {
        "description": "Set another user's rank.",
        "args": {"rank": "rank name or key", "user": "Discord user ID (required)"},
        "self_only": False,
    },
    "set_branch": {
        "description": "Set the branches a user belongs to. A member can be in several "
                       "branches at once. mode 'replace' (default) makes 'branches' their "
                       "complete new list, dropping any branch not named; 'add' and "
                       "'remove' change only the branches named. N/A alone with 'replace' "
                       "takes them out of every branch.",
        "args": {"branches": "list of branch names or keys",
                 "mode": "replace|add|remove",
                 "user": "Discord user ID (required)"},
        "self_only": False,
    },
    "set_primary_role": {
        "description": "Choose which line the user's single Roblox role comes from: the "
                       "mainline (N/A) or one of the branches they belong to. Omit 'user' "
                       "to mean the requester.",
        "args": {"line": "'mainline' / 'N/A', or a branch name",
                 "user": "optional Discord user ID"},
        "self_only": False,
    },
    "grant_role": {
        "description": "Give a user a grantable role (a role modifier held on top of their rank). "
                       "NOT a rank change — use set_rank for ranks.",
        "args": {"role": "grantable role name or key", "user": "Discord user ID (required)"},
        "self_only": False,
    },
    "revoke_role": {
        "description": "Take a grantable role back from a user.",
        "args": {"role": "grantable role name or key", "user": "Discord user ID (required)"},
        "self_only": False,
    },
    "set_status": {
        "description": "Set an activity status: ACTIVE, SEMI-ACTIVE or IN-ACTIVE.",
        "args": {"status": "ACTIVE|SEMI-ACTIVE|IN-ACTIVE", "user": "optional Discord user ID"},
        "self_only": False,
    },
    "set_loa": {
        "description": "Record a leave of absence in the form #/#/#, or NONE to clear.",
        "args": {"value": "#/#/# or NONE", "user": "optional Discord user ID"},
        "self_only": False,
    },
    "whois": {
        "description": "Show a PERSONNEL record.",
        "args": {"user": "optional Discord user ID"},
        "self_only": False,
    },
    "force_sync": {
        "description": "Re-push a record to Discord and Roblox.",
        "args": {"user": "optional Discord user ID"},
        "self_only": False,
    },
    "roles_status": {
        "description": "Integrity, synchronization and configuration report.",
        "args": {},
        "self_only": False,
    },
}


class ProposedAction:
    """A management action Angela believes the user asked for.

    Note what is absent: no actor, no rank, no permission, no authority of any
    kind. Those cannot be proposed, only resolved by the service.
    """

    def __init__(self, action, args=None, confidence="high", clarification=""):
        self.action = action
        self.args = args or {}
        self.confidence = confidence
        #: Set when Angela needs the user to disambiguate before anything runs.
        self.clarification = clarification

    def __repr__(self):
        return f"ProposedAction({self.action}, {self.args}, {self.confidence})"

    @property
    def needs_clarification(self):
        return bool(self.clarification) or not self.action

    @property
    def is_known(self):
        return self.action in ACTION_SPECS


# ── Capability briefing for Angela's conversational model ───────────────────

def capability_briefing():
    """What Angela is told about her own personnel-management abilities.

    Combines the static rules from persona.py with the live configuration, so
    the rank and branch names she quotes are the ones that actually exist.

    Returns "" when the system is unconfigured — she is not told she can do this
    until she genuinely can, otherwise she would promise members actions that
    cannot be carried out.
    """
    cfg = roles_config.current()
    if not cfg.is_configured():
        return ""

    try:
        from assistant.persona import MANAGEMENT_CAPABILITIES
    except ImportError:
        return ""

    parts = [MANAGEMENT_CAPABILITIES]

    ranks = [r.display for r in cfg.normal_ranks()]
    specials = [r.display for r in cfg.special_ranks()]
    branches = [b.display for b in cfg.branches.values()]

    if ranks:
        parts.append("\nCONFIGURED RANKS (most senior first):\n" + ", ".join(ranks))
    if specials:
        parts.append("CONFIGURED SPECIAL RANKS:\n" + ", ".join(specials))
    if branches:
        parts.append("CONFIGURED BRANCHES:\n" + ", ".join(branches))
    grantables = [g.display for g in cfg.grantable_roles.values()]
    if grantables:
        parts.append(
            "CONFIGURED GRANTABLE ROLES (modifiers held on top of a rank, not ranks):\n"
            + ", ".join(grantables)
        )

    parts.append(_CONVERSATION_LIMIT)
    return "\n".join(parts)


#: Appended to the briefing, which is only ever used for ordinary conversation.
#: Actions are run by handle_message() BEFORE the conversational model is
#: called, and when one runs, its outcome is the reply — the conversational
#: model is never consulted. So if this text is in her prompt, nothing ran for
#: the message she is answering. Without saying so outright she filled the gap
#: with "request submitted, I'll confirm when the backend is done".
_CONVERSATION_LIMIT = """
IN THIS CONVERSATION YOU CANNOT EXECUTE ANYTHING:
Personnel actions are carried out by a separate system that runs before you are
asked to reply. When it runs, its result is reported directly and you are not
involved. You are reading this, so NO action was run for the current message and
none is pending, queued or in progress. Nothing will be confirmed later.

So never say or imply that you have submitted, sent, queued, started, are
processing or will carry out a change, or that you will report back when the
system confirms it. If the member appears to want an action, tell them plainly
that it was not picked up as a command and nothing was changed, and ask them to
restate it clearly, for example: "@Angela set @user's rank to TEAM LEADER". They
can also use the /aria slash commands."""


# ── Intent detection ─────────────────────────────────────────────────────────

#: Cheap pre-filter. Avoids an LLM call on every message Angela receives —
#: only text that plausibly ASKS for a management action gets parsed.
#:
#: It used to pass any message containing a word like "role", "status",
#: "active", "record" or "who is", which in a chat about a roleplay
#: organisation is most of them. Every one of those cost a parser call, and the
#: parser, asked to read an ordinary remark as a command, would come back with
#: a clarification question — which surfaced as a "your request is incomplete"
#: reply to someone who had asked for nothing.
#:
#: So a message has to look like a request: an action verb together with
#: something that verb can act on, or one of the lookup/registration phrasings.
#: The parser is the second filter, and anything it does not recognise as a
#: request falls through to normal conversation silently (see parse_intent).
_ACTION_WORDS = re.compile(
    r"\b("
    r"set|change|update|make|put|move|transfer|reassign|assign|appoint|"
    r"re-?rank|derank|unrank|rankup|"
    r"promote|demote|give|grant|revoke|remove|strip|take|add|drop|"
    r"switch|swap|mark|clear|reset|log|"
    r"sync|resync|re-sync|synchroni[sz]e|register|verify|link"
    r")\b",
    re.IGNORECASE,
)

_TARGET_WORDS = re.compile(
    r"\b("
    r"rank|ranks|branch|branches|division|"
    r"timezone|time ?zone|tz|utc|gmt|"
    r"status|active|inactive|in-active|semi-?active|"
    r"loa|leave|"
    r"role|roles|primary|mainline|"
    r"record|records|personnel|roster|roblox|account"
    r")\b",
    re.IGNORECASE,
)

#: Phrasings that are requests on their own.
_STANDALONE_REQUESTS = re.compile(
    r"\b("
    r"whois|who ?is <@|"
    # "rank @x team leader": "rank" is a verb here only because a mention
    # follows it. On its own it is a noun ("my rank is low").
    r"rank\s+<@!?\d+>|"
    # Command-style words typed as one: "setrank", "derank", "giverole".
    r"(set|re|de|un)-?rank\b|rank-?up\b|"
    r"set-?(branch(es)?|status|loa|time-?zone|tz|primary|role)\b|"
    r"(give|grant|revoke|remove)-?role\b|"
    r"(what'?s|what is|show|check|look ?up|tell me|see)\b[^.?!\n]{0,40}"
    r"\b(my|his|her|their|<@!?\d+>)\s*'?s?\s+"
    r"(rank|branch|branches|record|status|time ?zone|loa|primary|role)|"
    r"register me|sign me up|"
    r"i('d| would)? (like|want|need) to (register|sign up|verify)|"
    r"(can|could|may) i (register|sign up|verify)|"
    r"(roles?|personnel|sync|system) (status|report|integrity)"
    r")",
    re.IGNORECASE,
)


def _names_configured_item(lowered):
    """Whether the text names a configured rank, branch or grantable role."""
    cfg = roles_config.current()
    names = (
        [r.display for r in cfg.ranks.values()]
        + [b.display for b in cfg.branches.values() if not b.is_na]
        + [g.display for g in cfg.grantable_roles.values()]
    )
    for name in names:
        name = name.strip().casefold()
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", lowered):
            return True
    # Multi-word names typed without their spacing ("teamleader",
    # "branch-head"). Only those: a short single word compacted would match
    # inside unrelated words.
    words = {roles_config.compact_name(w) for w in re.split(r"\s+", lowered)}
    for name in names:
        if re.search(r"[\s_\-]", name.strip()) and roles_config.compact_name(name) in words:
            return True
    return False


def looks_like_management_request(text):
    """Whether a message is worth parsing as a management command."""
    if not text or len(text.strip()) < 3:
        return False
    if _STANDALONE_REQUESTS.search(text):
        return True
    if not _ACTION_WORDS.search(text):
        return False
    # "put me in ECHELON", "give @x Event Host": the configured names count as
    # something to act on as much as the generic words do.
    return bool(_TARGET_WORDS.search(text)) or _names_configured_item(text.casefold())


def _build_parser_prompt():
    catalogue = []
    for name, spec in ACTION_SPECS.items():
        args = ", ".join(f"{k} ({v})" for k, v in spec["args"].items()) or "no arguments"
        catalogue.append(f"- {name}: {spec['description']} Arguments: {args}")

    cfg = roles_config.current()
    ranks = ", ".join(sorted(r.display for r in cfg.ranks.values())) or "(none configured yet)"
    branches = ", ".join(sorted(b.display for b in cfg.branches.values())) or "(none configured yet)"
    grantables = ", ".join(sorted(g.display for g in cfg.grantable_roles.values())) or "(none configured yet)"

    return (
        "You translate a L.O.T.U.S. member's message into ONE role-management action.\n\n"
        "AVAILABLE ACTIONS:\n" + "\n".join(catalogue) + "\n\n"
        f"CONFIGURED RANKS: {ranks}\n"
        f"CONFIGURED BRANCHES: {branches}\n"
        f"CONFIGURED GRANTABLE ROLES: {grantables}\n\n"
        "FIRST DECIDE WHETHER THIS IS A REQUEST AT ALL. Most messages are not.\n"
        "- It is a request ONLY if the member is directly asking YOU to carry out one "
        "  of the actions above, or to look up a record, now.\n"
        "- It is NOT a request when they: ask how ranks, branches or roles work; chat "
        "  about a rank, a promotion or a branch; joke; speculate; talk about what "
        "  someone else did; ask whether you are ABLE to do something; or talk to "
        "  somebody other than you.\n"
        "- If it is not a request, or you are not sure it is one, return the empty "
        "  result. Never answer a message that is not clearly a request with a "
        "  clarification question.\n"
        "- Use 'clarification' ONLY when the member clearly asked for one specific "
        "  action but left out something it needs (which user, which rank, ...). In "
        "  that case still put that action in 'action'.\n"
        "- 'confidence' is 'high' only when you are sure this is a request for that "
        "  action.\n\n"
        "RULES:\n"
        "- Members write tersely. \"rank @x team leader\", \"@x teamleader\", "
        "  \"promote @x to specialist\" are all set_rank requests.\n"
        "- Names may be written without spaces, in any case, or with dashes "
        "  (\"teamleader\", \"Team-Leader\"). Treat those as the configured name and "
        "  pass the configured name in the argument.\n"
        "- A name from CONFIGURED GRANTABLE ROLES means grant_role / revoke_role. "
        "  A name from CONFIGURED RANKS means set_rank. Never use one action for "
        "  the other's names; if a name is in neither list, ask via 'clarification'.\n"
        "- set_branch: a member can belong to several branches. 'branches' is always "
        "  a JSON list. \"Put @x in ECHELON and INTELLIGENCE\" -> mode replace with "
        "  both. \"Also add @x to MEDICAL\" -> mode add. \"Take @x out of R&D\" -> mode "
        "  remove. \"Move/set @x to ECHELON\" -> mode replace.\n"
        "- set_primary_role is about which Roblox role the member holds: the mainline "
        "  one or a branch-line one (\"switch my roblox role to my ECHELON line\", "
        "  \"put me back on mainline\").\n"
        "- Output JSON only, no prose, no markdown fences.\n"
        "- Never decide whether the user is permitted to do this. You do not "
        "  evaluate authority; the backend does. Just identify the request.\n"
        "- 'user' identifies WHO the request is about:\n"
        "    * The member is talking about themselves (\"my rank\", \"set me to...\", "
        "      \"I want\", or no one else is named) -> set user to \"me\".\n"
        "    * Someone else is <@123> mentioned -> use that numeric ID.\n"
        "    * Someone else is named but NOT mentioned -> do not guess an ID, and "
        "      do not fall back to \"me\"; ask for a mention via 'clarification'.\n"
        "- If the request is ambiguous, incomplete, or names a rank/branch that is "
        "  not in the configured lists, set 'clarification' to a short question, "
        "  still put the intended action in 'action', and set 'confidence' to "
        "  'high' if you are sure it is a request.\n"
        "- If the message is not a management request at all, return "
        '{"action": "", "args": {}, "clarification": ""}.\n\n'
        "OUTPUT SHAPE:\n"
        '{"action": "<name or empty>", "args": {...}, "confidence": "high|low", '
        '"clarification": "<question or empty>"}'
    )


async def parse_intent(text, mentioned_ids=None):
    """Turn a natural-language message into a ProposedAction.

    Returns None when the message is not a management request. Falls back to a
    clarification rather than a guess whenever the model output is unusable.
    """
    if not looks_like_management_request(text):
        return None

    try:
        from assistant.gemini import generate_json
    except ImportError:
        print("[Roles:Angela] assistant.gemini unavailable; intent parsing disabled.")
        return None

    hint = ""
    if mentioned_ids:
        hint = f"\n\nDiscord IDs mentioned in this message: {list(mentioned_ids)}"

    raw = await generate_json(_build_parser_prompt(), text + hint)
    if not raw:
        return None

    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        print(f"[Roles:Angela] Unparseable intent JSON: {raw[:200]!r}")
        return None

    if not isinstance(data, dict):
        return None

    action = str(data.get("action") or "").strip()
    confidence = str(data.get("confidence") or "high").strip().lower()

    # No action means the parser did not see a request for anything in
    # particular. That is ordinary conversation, and it goes to the normal
    # path — a "please be more specific" reply here is exactly the error people
    # kept getting for messages that asked for nothing. Likewise when the
    # parser itself is unsure.
    if not action or confidence != "high":
        return None

    proposed = ProposedAction(
        action=action,
        args=data.get("args") if isinstance(data.get("args"), dict) else {},
        confidence=confidence,
        clarification=str(data.get("clarification") or "").strip(),
    )

    if not proposed.is_known:
        # Not something she can do, so not a management request she can act
        # on; the conversational path can still answer it.
        print(f"[Roles:Angela] Model proposed unknown action {action!r}; ignoring.")
        return None

    return proposed


# ── Execution ────────────────────────────────────────────────────────────────

#: Returned when the request is explicitly about the requester themselves.
#: Distinct from None, which means "no target could be worked out" — collapsing
#: the two is what made "set my branch to medical" demand a mention of yourself.
SELF = "SELF"

#: Words a member uses to mean themselves.
_SELF_WORDS = {"me", "my", "mine", "myself", "self", "i", "own"}


def _target_id(args, actor_discord_id, required=False):
    """Resolve the target user from proposed arguments.

    Three distinct outcomes, and the difference matters:

        int   an explicit target, from a <@123> mention or a raw ID
        SELF  the requester themselves, said in so many words
        None  nobody identifiable - a name was typed with no mention, or the
              model named no one at all

    Only None should prompt "mention the user". SELF is a perfectly clear
    request, and whether the member may act on themselves is the permission
    layer's decision, not this function's.
    """
    raw = args.get("user") or args.get("target") or args.get("member")

    if raw is None or str(raw).strip() == "":
        # The model named nobody. For a self-only action that means the
        # requester; otherwise the caller decides whether to ask.
        return SELF if required else None

    text = str(raw).strip()

    match = re.search(r"\d{15,25}", text)
    if match:
        return int(match.group())

    if text.strip("@ ").casefold() in _SELF_WORDS:
        return SELF

    # A name with no mention. Deliberately not guessed at.
    return None


def _as_list(value):
    """A model-supplied list of names, which may arrive as a list or as one
    comma-separated string."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    return [
        part.strip()
        for item in items
        for part in str(item or "").split(",")
        if part.strip()
    ]


def _combine_branches(record, names, mode):
    """The complete branch list after adding or removing `names`.

    Returns (names, problem). With no record the names go through unchanged and
    the service reports the missing record in its own words.
    """
    if record is None:
        return names, ""

    cfg = roles_config.current()
    current = list(record.branch_keys)
    keys, unknown = [], []
    for name in names:
        branch = cfg.branch(name) or cfg.branch_by_display(name)
        if branch is None:
            unknown.append(name)
        elif not branch.is_na:
            keys.append(branch.key)

    if mode == "add":
        # Unknown names are passed on so the service can list what exists.
        return current + [k for k in keys if k not in current] + unknown, ""

    if unknown:
        return [], f"{', '.join(f'`{n}`' for n in unknown)} is not a configured branch."
    remaining = [k for k in current if k not in keys]
    return remaining or [roles_config.NA_BRANCH_KEY], ""


async def execute(proposed, actor_discord_id, guild_id=None, channel_id=None,
                  actor_username=""):
    """Run a proposed action as the given Discord user.

    `actor_discord_id` must be the real message author's ID, read from Discord.
    It is the only identity the authorization layer consults, and the model
    cannot influence it.

    `actor_username` is the author's account username, read from Discord in the
    same way. It is display data for the roster only and carries no authority.
    """
    if proposed is None or not proposed.is_known:
        return ActionResult.invalid("No recognizable management action.")

    context = ActionContext(
        actor_discord_id=actor_discord_id,
        origin=ActionOrigin.ANGELA,
        guild_id=guild_id,
        channel_id=channel_id,
    )

    args = proposed.args or {}
    action = proposed.action
    spec = ACTION_SPECS[action]

    # A self-only action can never be pointed at somebody else, whatever the
    # model emitted.
    resolved = SELF if spec["self_only"] else _target_id(args, actor_discord_id)

    # SELF collapses to None for the service, which reads "no target given" as
    # "the requester". Actions that need an explicit person check `resolved`
    # instead, so they can tell "themselves" apart from "nobody".
    target_id = None if resolved is SELF else resolved

    debug(
        f"{context.log_prefix()} ANGELA action={action} actor={actor_discord_id} "
        f"target={target_id if target_id else 'self' if resolved is SELF else 'unresolved'} "
        f"args={ {k: v for k, v in args.items() if k != 'user'} }"
    )

    try:
        # Using Angela for management at all is its own permission, checked
        # before the action's own. It can only take ability away: a member
        # who passes still needs the action's permission as usual.
        gate = service.authorize_angela(context)
        if gate is not None:
            return gate

        if action == "register":
            return await service.register(
                context, discord_username=actor_username or str(actor_discord_id)
            )

        if action == "set_timezone":
            value = args.get("timezone") or args.get("value")
            if not value:
                return ActionResult.invalid("No timezone given.")
            return await service.set_timezone(context, str(value), target_id)

        if action == "set_rank":
            value = args.get("rank") or args.get("value")
            if not value:
                return ActionResult.invalid("No rank given.")
            if resolved is None:
                return ActionResult.invalid("Mention the user whose rank should change.")
            # Self-directed requests go through; whether the member may rank
            # themselves is the permission layer's call, not this one's.
            return await service.set_rank(
                context, str(value), target_id or actor_discord_id
            )

        if action == "set_branch":
            names = _as_list(args.get("branches") or args.get("branch") or args.get("value"))
            if not names:
                return ActionResult.invalid("No branch given.")
            if resolved is None:
                return ActionResult.invalid("Mention the user whose branches should change.")
            target = target_id or actor_discord_id
            mode = str(args.get("mode") or "replace").strip().lower()
            if mode in ("add", "remove"):
                # The service only knows "replace", which is what the command
                # does too. Adding or removing one branch is turned into the
                # complete new list here, from the member's current branches.
                names, problem = _combine_branches(service.find_record(target), names, mode)
                if problem:
                    return ActionResult.invalid(problem)
            return await service.set_branches(context, names, target)

        if action == "set_primary_role":
            value = args.get("line") or args.get("value") or args.get("branch")
            if not value:
                return ActionResult.invalid(
                    "Say which line: the mainline, or one of the member's branches."
                )
            return await service.set_primary_role(context, str(value), target_id)

        if action in ("grant_role", "revoke_role"):
            value = args.get("role") or args.get("value")
            if not value:
                return ActionResult.invalid("No grantable role given.")
            if resolved is None:
                return ActionResult.invalid(
                    "Mention the user whose grantable role should change."
                )
            method = service.grant_role if action == "grant_role" else service.revoke_role
            return await method(context, str(value), target_id or actor_discord_id)

        if action == "set_status":
            value = args.get("status") or args.get("value")
            if not value:
                return ActionResult.invalid("No status given.")
            return await service.set_status(context, str(value), target_id)

        if action == "set_loa":
            value = args.get("value") or args.get("loa")
            if not value:
                return ActionResult.invalid("No LOA value given.")
            return await service.set_loa(context, str(value), target_id)

        if action == "whois":
            return await service.get_record(context, target_id)

        if action == "force_sync":
            return await service.force_sync(context, target_id)

        if action == "roles_status":
            return await service.inspect(context)

    except Exception as exc:
        print(f"{context.log_prefix()} ANGELA action failed: {type(exc).__name__}: {exc}")
        return ActionResult.error(f"The operation failed: {type(exc).__name__}: {exc}")

    return ActionResult.invalid(f"Action `{action}` is not wired up.")


# ── Response generation ──────────────────────────────────────────────────────

_RESPONSE_PROMPT = (
    "You are Angela S.T.R.T.S. reporting the outcome of a role-management "
    "operation a member asked you to perform.\n\n"
    "Rules:\n"
    "- Stay in character: dry, precise, mildly exasperated when warranted.\n"
    "- Report the outcome faithfully. Do not soften a refusal into a maybe, and "
    "  do not claim anything succeeded that did not.\n"
    "- If the request was refused, state that plainly and give the stated reason. "
    "  Never suggest a way around it — you do not decide authorization.\n"
    "- If the request was unclear or inefficient, say what you need instead.\n"
    "- Two or three sentences. No markdown headers, no bullet lists.\n"
)


async def narrate(result, user_request="", user_name=""):
    """Have Angela phrase an ActionResult in her own voice.

    Falls back to the service's own message if the model is unavailable — the
    user always gets the truthful outcome, styled or not.
    """
    try:
        from assistant.gemini import generate_plain
    except ImportError:
        return result.message

    outcome = {
        ActionStatus.OK: "SUCCEEDED",
        ActionStatus.DENIED: "REFUSED — the member is not authorized",
        ActionStatus.INVALID: "REJECTED — the request was invalid or incomplete",
        ActionStatus.NOT_FOUND: "FAILED — no such record",
        ActionStatus.ERROR: "FAILED — an internal error occurred",
    }[result.status]

    prompt = (
        f"Member: {user_name or 'a member'}\n"
        f"They asked: {user_request[:400] or '(not recorded)'}\n"
        f"Outcome: {outcome}\n"
        f"System message (this is the factual result — do not contradict it):\n"
        f"{result.message[:800]}\n\n"
        f"Report this to them as Angela."
    )

    try:
        response = await generate_plain(_RESPONSE_PROMPT, prompt)
    except Exception as exc:
        print(f"[Roles:Angela] Narration failed: {type(exc).__name__}: {exc}")
        return result.message

    return response or result.message


# ── Fabrication guard for the conversational path ────────────────────────────
#
# The instruction in _CONVERSATION_LIMIT is not enough on its own: the small
# model ignores it, especially once her history already holds an earlier
# "request submitted" reply. So conversational replies to anything that looks
# like a management request are checked in code. A reply that claims an action
# was run, sent or is under way is replaced with the truth. When it fires on a
# reply that only mentioned an action, the replacement is still accurate,
# because a conversational reply never runs anything.

_CLAIMS_ACTION = re.compile(
    r"\b("
    r"submit(ted|ting)?|process(ed|ing)|queu(ed|ing)|initiat(ed|ing)|"
    r"execut(ed|ing)|forward(ed|ing)|routed|relay(ed|ing)|"
    r"updat(ed|ing)|appl(ied|ying)|promot(ed|ing)|demot(ed|ing)|"
    r"grant(ed|ing)|revok(ed|ing)|assign(ed|ing)|"
    r"(has|have) been (set|changed|moved|given|removed)|"
    r"(should|will) (now )?(reflect|update|be updated|take effect)|"
    r"consider it (done|handled)|done and done|all set"
    r")\b",
    re.IGNORECASE,
)

#: The verdict she gives instead. Written plainly: this is the one reply that
#: must not be misread.
NOT_EXECUTED_REPLY = (
    "That was not picked up as a command, so nothing was changed. Say it as, "
    "for example, `@Angela set @user's rank to TEAM LEADER` (the rank must be "
    "one of the configured ones), or use `/aria set rank`."
)


def might_be_request(text):
    """Looser than looks_like_management_request(): also counts a message that
    mentions someone together with a rank, branch or role word. Used only to
    decide whether a conversational reply needs checking, never to act."""
    if looks_like_management_request(text):
        return True
    if not re.search(r"<@!?\d+>", text or ""):
        return False
    return bool(_TARGET_WORDS.search(text)) or _names_configured_item(text.casefold())


def guard_reply(user_text, reply):
    """Replace a conversational reply that claims to have carried out (or
    started) a management action. Returns the reply to send."""
    if not reply or not might_be_request(user_text):
        return reply
    if not _CLAIMS_ACTION.search(reply):
        return reply
    print(f"[Roles:Angela] Replaced a conversational reply claiming an action: {reply[:160]!r}")
    return NOT_EXECUTED_REPLY


# ── Entry point used by assistant/bot.py ─────────────────────────────────────

async def handle_message(message, cleaned_text):
    """Try to handle a message as a role-management request.

    Returns the reply text, or None if this was not a management request and
    Angela's normal conversational path should handle it.
    """
    if not roles_config.current().is_configured():
        return None

    mentioned_ids = [u.id for u in message.mentions if not u.bot]

    proposed = await parse_intent(cleaned_text, mentioned_ids)
    if proposed is None:
        return None

    if proposed.needs_clarification:
        return await narrate(
            ActionResult.invalid(
                proposed.clarification or "I could not tell what you were asking for."
            ),
            cleaned_text,
            message.author.display_name,
        )

    result = await execute(
        proposed,
        actor_discord_id=message.author.id,  # the real author. Not model-supplied.
        # Account username, not display_name: display_name is the per-server
        # nickname, and the roster records the account.
        actor_username=message.author.name,
        guild_id=message.guild.id if message.guild else None,
        channel_id=message.channel.id,
    )

    # A verification link binds whoever opens it. Angela answers in-channel, so
    # it must never appear in her reply — it goes to the author by DM instead.
    auth_url = result.detail.get("auth_url")
    if result.ok and auth_url:
        delivered = await _dm_auth_url(message.author, auth_url)
        if delivered:
            return await narrate(
                ActionResult.success(
                    "I have sent you a private verification link. Open it to link "
                    "your Roblox account."
                ),
                cleaned_text, message.author.display_name,
            )
        return await narrate(
            ActionResult.invalid(
                "I could not send you a direct message, and this link must not be "
                "posted in a channel. Enable DMs from server members, or use the "
                "/aria register command instead."
            ),
            cleaned_text, message.author.display_name,
        )

    return await narrate(result, cleaned_text, message.author.display_name)


async def _dm_auth_url(user, auth_url):
    """Send a verification link privately. Returns False if DMs are closed."""
    try:
        await user.send(
            "**Link your Roblox account**\n"
            f"{auth_url}\n\n"
            "This link is yours alone and expires shortly. Do not share it — "
            "whoever opens it links *their* Roblox account to *your* Discord account."
        )
        return True
    except Exception as exc:
        print(f"[Roles:Angela] Could not DM verification link: {type(exc).__name__}: {exc}")
        return False
