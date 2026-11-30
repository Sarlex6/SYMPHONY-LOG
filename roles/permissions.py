"""Centralized authorization.

The ONLY place in the system that decides whether an action is allowed. Commands
and Angela both route through `check()`; neither implements a rank check of its
own.

Two rules make this trustworthy:

  1. Authority comes from the authoritative Google Sheet record for the acting
     Discord ID — never from a Discord role. Discord roles are a synchronized
     *output* of the sheet, so treating one as proof of rank would let a stale or
     manually granted role become a privilege escalation.

  2. It fails closed. A permission with no configured rule is denied, and the
     denial says which rule is missing. The real hierarchy has not been specified
     yet; guessing at it would silently hand out authority.
"""

from roles import config as roles_config
from roles.config import Permission, Relation
from roles.models import ActionOrigin


class PermissionDecision:
    """Why an action was allowed or refused."""

    def __init__(self, allowed, reason="", permission="", relation="", unconfigured=False):
        self.allowed = allowed
        self.reason = reason
        self.permission = permission
        self.relation = relation
        #: True when the refusal is "nobody has defined this yet" rather than
        #: "you specifically may not". Worth phrasing differently to the user.
        self.unconfigured = unconfigured

    def __bool__(self):
        return self.allowed

    def __repr__(self):
        verdict = "ALLOW" if self.allowed else "DENY"
        return f"PermissionDecision({verdict}, {self.permission}, {self.reason!r})"

    @classmethod
    def allow(cls, permission, relation="", reason=""):
        return cls(True, reason or "Authorized.", permission, relation)

    @classmethod
    def deny(cls, permission, reason, relation="", unconfigured=False):
        return cls(False, reason, permission, relation, unconfigured)


# ── Rank comparison ──────────────────────────────────────────────────────────

def rank_order(record, cfg):
    """Numeric seniority of a record's rank, or None when unresolvable."""
    if record is None:
        return None
    rank = cfg.rank(record.rank_key)
    return rank.order if rank else None


def relation_of(actor, target, cfg):
    """How `target` relates to `actor`, by configured rank order."""
    if actor is None:
        return Relation.UNRANKED
    if target is None:
        return Relation.UNRANKED
    if actor.record_uid and actor.record_uid == target.record_uid:
        return Relation.SELF
    if actor.discord_id and actor.discord_id == target.discord_id:
        return Relation.SELF

    actor_order = rank_order(actor, cfg)
    target_order = rank_order(target, cfg)

    if actor_order is None or target_order is None:
        return Relation.UNRANKED
    if target_order < actor_order:
        return Relation.LOWER
    if target_order > actor_order:
        return Relation.HIGHER
    return Relation.EQUAL


# ── The check ────────────────────────────────────────────────────────────────

def check(permission, actor_record, target_record=None, cfg=None, actor_discord_id=None,
          origin=ActionOrigin.DISCORD_COMMAND):
    """Decide whether `actor_record` may perform `permission` on `target_record`.

    `origin` is accepted for logging only. A request arriving through Angela is
    evaluated identically to one typed as a slash command — same actor record,
    same rules, same outcome.
    """
    cfg = cfg or roles_config.current()
    permissions = cfg.permissions

    # Bootstrap allowlist. Deliberately empty by default; it exists because
    # nobody has a rank before the sheet is configured.
    effective_id = actor_discord_id or (actor_record.discord_id if actor_record else None)
    if effective_id and effective_id in permissions.bootstrap_discord_ids:
        return PermissionDecision.allow(
            permission, reason="Bootstrap administrator."
        )

    if actor_record is None:
        # Registering yourself is the one thing an unregistered user can do.
        if permission == Permission.REGISTER_SELF:
            rule = permissions.rule_for(permission)
            for grant in rule.grants:
                # An unregistered actor has no rank, so only an unconditional
                # SELF grant can apply here.
                if (Relation.SELF in grant.allowed_relations
                        and grant.min_rank_order is None
                        and not grant.allowed_categories):
                    return PermissionDecision.allow(permission, Relation.SELF)
        return PermissionDecision.deny(
            permission,
            "You have no PERSONNEL record. Use /aria register in the main server first.",
            Relation.UNRANKED,
        )

    rule = permissions.rule_for(permission)

    if not rule.is_configured():
        if permissions.default_decision == "ALLOW":
            return PermissionDecision.allow(
                permission, reason="No rule configured; default_decision is ALLOW."
            )
        note = f" ({rule.note})" if rule.note else ""
        return PermissionDecision.deny(
            permission,
            f"Nobody is authorized to {Permission.label(permission)} yet: "
            f"`{permission}` has no rule in roles_config.json{note}.",
            unconfigured=True,
        )

    relation = relation_of(actor_record, target_record, cfg)

    # Grants are alternatives: the first one that matches authorizes the action.
    # This is what lets one permission mean "anyone, on themselves — OR a high
    # rank, on someone below them".
    for grant in rule.grants:
        if not grant.is_configured():
            continue
        if _grant_matches(grant, actor_record, relation, cfg):
            return PermissionDecision.allow(permission, relation)

    return PermissionDecision.deny(
        permission, _explain_denial(permission, relation, rule, target_record), relation,
    )


def check_assignable_rank(actor_record, rank, cfg=None, actor_discord_id=None,
                          target_record=None):
    """Decide whether the actor may hand out `rank` at all.

    `check(SET_RANK, ...)` only looks at who the target is NOW. On its own that
    lets anyone who may re-rank a junior member lift them to any rank in the
    configuration, including above themselves. This is the other half, in two
    layers:

      1. Nobody assigns a rank senior to their own. Their own rank is the
         ceiling, and it is included — a rank can be handed to a peer-to-be,
         never to a superior-to-be.
      2. A SET_RANK grant may carry `max_assignable_rank_order`, a tighter cap
         for actors authorized through that grant. The cap is the highest one
         among the grants the actor matches for this target (a matching grant
         without a cap counts as "own rank"), so a more senior grant lifts the
         limit of a junior one. Both the rank handed out AND the target's
         current rank must be within it: a cap of 6 means "manages ranks up to
         6", not "may demote anyone below you as long as it is to 6 or less".

    Bootstrap administrators are exempt for the same reason they are exempt from
    check(): they have to be able to seed the first ranks.
    """
    cfg = cfg or roles_config.current()

    effective_id = actor_discord_id or (actor_record.discord_id if actor_record else None)
    if effective_id and effective_id in cfg.permissions.bootstrap_discord_ids:
        return PermissionDecision.allow(
            Permission.SET_RANK, reason="Bootstrap administrator."
        )

    actor_order = rank_order(actor_record, cfg)
    if actor_order is None:
        return PermissionDecision.deny(
            Permission.SET_RANK,
            "Your own rank cannot be resolved, so you cannot assign ranks.",
            Relation.UNRANKED,
        )

    if rank.order > actor_order:
        own = cfg.rank(actor_record.rank_key)
        return PermissionDecision.deny(
            Permission.SET_RANK,
            f"You cannot assign **{rank.display}**: it is senior to your own rank "
            f"({own.display if own else actor_record.rank_key}). You can assign "
            f"ranks up to and including your own.",
        )

    limit = assignable_rank_limit(actor_record, target_record, cfg)
    if limit is None:
        # No SET_RANK grant matches this actor/target pair. check() should have
        # refused already; refuse here too rather than assume.
        return PermissionDecision.deny(
            Permission.SET_RANK,
            "None of your SET_RANK grants covers this member, so you cannot "
            "assign them a rank.",
        )

    if rank.order > limit:
        return PermissionDecision.deny(
            Permission.SET_RANK,
            f"You cannot assign **{rank.display}** (order {rank.order}): your rank "
            f"lets you assign ranks up to order {_describe_order(limit, cfg)} only.",
        )

    target_order = rank_order(target_record, cfg)
    if target_order is not None and target_order > limit:
        current = cfg.rank(target_record.rank_key)
        return PermissionDecision.deny(
            Permission.SET_RANK,
            f"You cannot change the rank of {target_record.label()}: they hold "
            f"**{current.display if current else target_record.rank_key}** "
            f"(order {target_order}), and your rank lets you manage ranks up to "
            f"order {_describe_order(limit, cfg)} only.",
        )

    return PermissionDecision.allow(Permission.SET_RANK)


def assignable_rank_limit(actor_record, target_record, cfg=None):
    """Highest rank order the actor may manage on this target, or None if no
    SET_RANK grant matches.

    Each matching grant contributes its `max_assignable_rank_order`, or the
    actor's own order when it has none; the most generous wins. Never above the
    actor's own order.
    """
    cfg = cfg or roles_config.current()
    actor_order = rank_order(actor_record, cfg)
    if actor_order is None:
        return None

    rule = cfg.permissions.rule_for(Permission.SET_RANK)
    relation = relation_of(actor_record, target_record, cfg)

    limits = []
    for grant in rule.grants:
        if not grant.is_configured() or not _grant_matches(grant, actor_record, relation, cfg):
            continue
        cap = grant.max_assignable_rank_order
        limits.append(actor_order if cap is None else min(cap, actor_order))

    return max(limits) if limits else None


def _describe_order(order, cfg):
    """'6 (SENIOR SPECIALIST)' — the normal rank at that order, if there is one."""
    for rank in cfg.ranks.values():
        if rank.order == order and not getattr(rank, "special", False):
            return f"{order} ({rank.display})"
    return str(order)


def _grant_matches(grant, actor_record, relation, cfg):
    """Whether one grant's conditions all hold. Conditions within a grant are ANDed."""
    if relation not in grant.allowed_relations:
        return False

    actor_order = rank_order(actor_record, cfg)

    if grant.min_rank_order is not None:
        if actor_order is None or actor_order < grant.min_rank_order:
            return False

    if grant.allowed_categories:
        if _category_of(actor_record, cfg) not in grant.allowed_categories:
            return False

    if grant.actor_holds_grantable:
        held = set(getattr(actor_record, "grants", ()) or ())
        if not held & set(grant.actor_holds_grantable):
            return False

    return True


def check_grantable(actor_record, target_record, grantable_key, tags, cfg=None,
                    actor_discord_id=None):
    """Decide whether the actor may give or revoke THIS grantable role.

    `check(GRANT_ROLE, ...)` only says the actor may use /grant on the target
    through at least one grant. A grant can be limited to grantable roles
    carrying certain tags (`grantable_tags`), so this checks that one of the
    grants the actor actually matches covers this particular role. A grant
    without tags covers everything; an untagged role is only covered by such a
    grant — so a newly added grantable is restricted until it is tagged.
    """
    cfg = cfg or roles_config.current()

    effective_id = actor_discord_id or (actor_record.discord_id if actor_record else None)
    if effective_id and effective_id in cfg.permissions.bootstrap_discord_ids:
        return PermissionDecision.allow(Permission.GRANT_ROLE, reason="Bootstrap administrator.")

    if actor_record is None:
        return PermissionDecision.deny(
            Permission.GRANT_ROLE,
            "You have no PERSONNEL record. Use /aria register in the main server first.",
            Relation.UNRANKED,
        )

    rule = cfg.permissions.rule_for(Permission.GRANT_ROLE)
    relation = relation_of(actor_record, target_record, cfg)
    tags = set(tags or ())

    for grant in rule.grants:
        if not grant.is_configured() or not _grant_matches(grant, actor_record, relation, cfg):
            continue
        if not grant.grantable_tags or tags & set(grant.grantable_tags):
            return PermissionDecision.allow(Permission.GRANT_ROLE, relation)

    grantable = cfg.grantable(grantable_key)
    name = grantable.display if grantable else grantable_key
    return PermissionDecision.deny(
        Permission.GRANT_ROLE,
        f"You are not authorized to give or revoke **{name}**. "
        f"Allowed: {rule.describe()}.",
        relation,
    )


def _category_of(record, cfg):
    rank = cfg.rank(record.rank_key)
    if rank and rank.category:
        return rank.category
    return record.category


def _explain_denial(permission, relation, rule, target_record=None):
    """Say what was attempted and what the permission actually allows.

    Phrased around what the member tried to do ("give or revoke grantable
    roles"), not the internal permission name, so two commands that share a
    rule still refuse in their own words.
    """
    attempted = {
        Relation.SELF: "for yourself",
        Relation.LOWER: "for a lower-ranked user",
        Relation.EQUAL: "for a user of equal rank",
        Relation.HIGHER: "for a higher-ranked user",
        Relation.UNRANKED: (
            "for a user whose rank cannot be resolved" if target_record is not None
            else "for a user with no PERSONNEL record"
        ),
    }.get(relation, "for that user")

    return (
        f"You are not authorized to {Permission.label(permission)} {attempted}. "
        f"Allowed: {rule.describe()}."
    )


# ── Introspection ────────────────────────────────────────────────────────────

def describe_permissions(actor_record, cfg=None):
    """What the acting user may currently do, for a /permissions style command."""
    cfg = cfg or roles_config.current()
    summary = {}
    for permission in Permission.ALL:
        decision = check(permission, actor_record, actor_record, cfg)
        summary[permission] = {
            "allowed": decision.allowed,
            "reason": decision.reason,
            "unconfigured": decision.unconfigured,
        }
    return summary


def unconfigured_permissions(cfg=None):
    """Permissions still awaiting a rule. Surfaced by /roles config status."""
    cfg = cfg or roles_config.current()
    return [p for p in Permission.ALL if not cfg.permissions.rule_for(p).is_configured()]


def audit_line(context, permission, decision, target_record=None):
    """Uniform authorization log line. Every decision is logged, allow or deny."""
    target = target_record.label() if target_record else "-"
    verdict = "ALLOW" if decision.allowed else "DENY"
    return (
        f"{context.log_prefix()} AUTHZ {verdict} {permission} "
        f"actor={context.actor_discord_id} origin={context.origin.value} "
        f"target={target} relation={decision.relation or '-'} :: {decision.reason}"
    )
