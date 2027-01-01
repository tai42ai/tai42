"""One holder gather per action, shared by the action's gate and its preview.

A gate refuses on exactly the holders its preview door reports, because both read the same
gather. Every gather only reads: a referee answers holders and changes nothing. A gather judges
one configuration (:class:`JudgedConfig`). A rename and a delete read one gather
(:func:`_holders_by_tool`): the other stored presets composing the tool, then one configuration
holder set (:func:`configuration_holders`) — the settings calling a tool and the tool-extensions
map extending it, the gather's own legs over the configuration, then every referee registered on
the action's seam. A stored preset body the reference walk cannot read fails the gather with its
500, except in the delete of a preset whose own body the walk cannot read: that delete is the
door that clears such a body, so of the composers only the readable ones hold it. An account's end
that removes things reads the referees of each thing's own kind and, for a thing tools were served
under, the presets built over those tools and that same gather over them (:func:`account_end_holders`). The refusal, the
preview and the account's end render the caller's view: a holder the caller may not read — under a feature tag the
caller's role may not read, or a record of an owned kind outside the caller's reach — is shown
as a count, never by name.

A preset version that drops extension branches is refused on the presets, the hooks and the
schedules that use them alone (:func:`dropped_branch_holders`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.manifest import ExtensionElement
from tai42_contract.presets import PRESET_KIND
from tai42_contract.tools import ReferenceHolder, ToolDeleteReferee, ToolRenameReferee

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import union_tool_extensions
from tai42_skeleton.operations import reference_graph
from tai42_skeleton.operations.caller_view import CallerView, NamedRecord, WithheldRecords, caller_view, caller_views
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.reference_check import RegistryReference
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.ownership.end_rows import RemovedNames
from tai42_skeleton.template.referee_answers import checked_holders, is_holder_list, referee_name
from tai42_skeleton.template.stored_refs import StoredRefSetting
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.binding.branch import branch_names

_ByNameReferee = ToolRenameReferee | ToolDeleteReferee


async def removed_by_delete(name: str) -> list[str]:
    """The tool names a delete of preset ``name`` removes from the live namespace.

    ``[]`` when a live tool that is not the preset holds ``name``: the record was never
    registered, so its delete removes nothing — no holder is asked about, no cascade runs, no
    overlay row changes. Otherwise ``name`` and the extension branch tools bound off it.
    """
    if await instance.app.preset_manager.name_conflicts(name):
        return []
    return [name, *instance.app.tools.branches_of(name)]


def _checked_by_name(referee: object, answer: object, asked: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """``answer`` when it maps asked names to lists of ``ReferenceHolder``; any other answer is the referee's bug."""
    if not isinstance(answer, dict) or not all(
        key in asked and is_holder_list(holders) for key, holders in answer.items()
    ):
        raise TypeError(
            f"referee {referee_name(referee)} answered {answer!r} for {sorted(asked)!r}; a referee answers "
            "a dict from asked names to lists of ReferenceHolder"
        )
    return answer


async def _asked_once(
    referees: Sequence[_ByNameReferee], names: Sequence[str]
) -> list[dict[str, list[ReferenceHolder]]]:
    """Each referee's answer for all of ``names`` together, one ask per referee, in registration order."""
    asked = frozenset(names)
    return [_checked_by_name(referee, await referee(asked), asked) for referee in referees]


@dataclass(frozen=True)
class JudgedConfig:
    """The configuration a holder check judges: the stored presets, the walked settings and the tool-extensions map.

    A rename, a delete and their previews judge the live one (:meth:`live`); the unpick check of a
    config write judges the write's candidate. Each walks the settings once; a settings value the
    platform cannot read raises there: a ``ValueError`` of :meth:`build`, the caller's 500 of :meth:`live`.

    ``stored_extensions`` is every combo by served tool name of the configuration an unpick starts from,
    which the judged one may no longer hold.
    """

    presets: StoredPresets
    settings_references: Sequence[tuple[StoredRefSetting, Sequence[RegistryReference]]]
    tool_extensions: Mapping[str, Sequence[Any]]
    stored_extensions: Mapping[str, Sequence[Any]] = field(default_factory=dict)

    def stored_branches_of(self, tool: str) -> list[str]:
        """The extension branches ``tool`` has in the configuration the unpick starts from, bound here or not."""
        return sorted(branch_names(tool, self.stored_extensions.get(tool, ())))

    @classmethod
    async def build(
        cls,
        presets: StoredPresets,
        env: Mapping[str, str],
        tool_extensions: Mapping[str, Sequence[Any]],
        stored_extensions: Mapping[str, Sequence[Any]] | None = None,
    ) -> JudgedConfig:
        """Over ``presets``, the settings ``env`` gives walked now, and ``tool_extensions``.

        An unpick starts from ``stored_extensions``; not given, from ``tool_extensions``.
        """
        started = tool_extensions if stored_extensions is None else stored_extensions
        return cls._over(presets, await reference_graph.settings_references(env), tool_extensions, started)

    @classmethod
    def _over(
        cls,
        presets: StoredPresets,
        walked: Sequence[tuple[StoredRefSetting, Sequence[RegistryReference]]],
        tool_extensions: Mapping[str, Sequence[Any]],
        stored_extensions: Mapping[str, Sequence[Any]],
    ) -> JudgedConfig:
        return cls(
            presets=presets,
            settings_references=tuple((setting, tuple(refs)) for setting, refs in walked),
            tool_extensions=tool_extensions,
            stored_extensions=stored_extensions,
        )

    @classmethod
    async def live(
        cls, op_name: str, mounted_extensions: Mapping[str, Sequence[Sequence[ExtensionElement]]] | None = None
    ) -> JudgedConfig:
        """The stored presets, the deployment's settings judged for ``op_name`` and the live manifest's map.

        An unpick starts from that map and ``mounted_extensions``, the combos by served name that the stored
        settings of the mounted server it is of hold.
        """
        from tai42_skeleton.config.service import ConfigService

        presets = await StoredPresets.read()
        env = await ConfigService.from_app().read_deployment_settings(op_name)
        walked = await reference_graph.deployment_settings_references(env)
        extensions = instance.app.admin.live_manifest_typed.tool_extensions
        return cls._over(presets, walked, extensions, union_tool_extensions([extensions, mounted_extensions or {}], {}))

    def setting_holders(self, names: Collection[str]) -> dict[str, list[ReferenceHolder]]:
        """One setting holder per distinct ``(setting, held name, site)`` whose value calls a tool in ``names``."""
        held: set[tuple[str, str, str]] = set()
        holders: dict[str, list[ReferenceHolder]] = {}
        for setting, refs in self.settings_references:
            for ref in refs:
                if ref.registry != "tool" or ref.name not in names:
                    continue
                if ref.site is None:
                    raise RuntimeError(f"setting {setting.env_var} names tool {ref.name!r} at no site")
                if (setting.env_var, ref.name, ref.site) in held:
                    continue
                held.add((setting.env_var, ref.name, ref.site))
                holders.setdefault(ref.name, []).append(
                    holder_kinds.SETTING.holder(
                        name=setting.env_var,
                        locator={"site": ref.site},
                        summary=f"setting {setting.env_var!r} names {ref.name!r} at {ref.site}",
                    )
                )
        return holders

    def tool_extension_holders(self, names: Collection[str]) -> dict[str, list[ReferenceHolder]]:
        """One tool-extensions holder per name in ``names`` whose map entry is non-empty."""
        return {
            name: [holder_kinds.TOOL_EXTENSIONS.holder(name=name, summary=f"tool-extensions map entry for {name!r}")]
            for name in sorted(names)
            if self.tool_extensions.get(name)
        }


async def configuration_holders(
    names: Sequence[str], config: JudgedConfig, referees: Sequence[_ByNameReferee]
) -> list[dict[str, list[ReferenceHolder]]]:
    """The holders of ``names`` a rename and a delete both read, each answer keyed by held name.

    The settings in ``config`` calling one of ``names``, then its tool-extensions entries, then
    each of ``referees``' answers in registration order, each asked once for every name together.
    """
    return [config.setting_holders(names), config.tool_extension_holders(names), *await _asked_once(referees, names)]


def _in_order(answers: Sequence[Mapping[str, list[ReferenceHolder]]], names: Sequence[str]) -> list[ReferenceHolder]:
    """Each answer's holders of ``names``, answer by answer, each in ``names``' order."""
    return [holder for answer in answers for name in names for holder in answer.get(name, [])]


async def holders_by_name(referees: Sequence[_ByNameReferee], names: Sequence[str]) -> dict[str, list[ReferenceHolder]]:
    """Every holder ``referees`` answer of each of ``names``, each referee asked once for every name together."""
    answers = await _asked_once(referees, names)
    return {name: _in_order(answers, [name]) for name in names}


def built_over_first(
    names: Collection[str], presets: StoredPresets, others: Sequence[ReferenceHolder]
) -> list[ReferenceHolder]:
    """One preset holder per stored preset of ``presets`` whose base tool is one of ``names``, then ``others``.

    A reference (one kind, tag, name and place) is listed once, as it is first named.
    """
    built = [
        holder_kinds.PRESET.holder(name=preset, summary=f"preset {preset!r} has base tool {body.base_tool!r}")
        for preset, body in sorted(presets.bodies.items())
        if body.base_tool in names
    ]
    listed: dict[tuple[str, str, str, tuple[tuple[str, str | int], ...]], ReferenceHolder] = {}
    for holder in (*built, *others):
        listed.setdefault((holder.kind, holder.tag, holder.name, tuple(sorted(holder.locator.items()))), holder)
    return list(listed.values())


def _composer_holders(compositions: Mapping[str, Sequence[str]]) -> list[ReferenceHolder]:
    """One preset holder per composer in ``compositions``, each with the names it composes."""
    return [
        holder_kinds.PRESET.holder(
            name=composer, summary=f"preset {composer!r} composes {', '.join(repr(name) for name in composed)}"
        )
        for composer, composed in compositions.items()
    ]


async def _holders_by_tool(
    tools: Mapping[str, Sequence[str]],
    config: JudgedConfig,
    referees: Sequence[_ByNameReferee],
    *,
    readable_composers_only: bool = False,
) -> dict[str, list[ReferenceHolder]]:
    """Every live holder in ``config`` of each tool in ``tools`` or one of its branches, keyed by that tool.

    ``tools`` maps each tool to its extension branches. A tool's holders are the
    OTHER presets in ``config`` whose active body composes the tool or one of its branches (with
    ``readable_composers_only``, among the bodies the walk can read), then the
    :func:`configuration_holders` of the tool and its branches over ``referees``, which are asked
    once for every name together, even when ``tools`` is empty.
    """
    names = list(dict.fromkeys(name for tool, branches in tools.items() for name in (tool, *branches)))
    answers = await configuration_holders(names, config, referees)
    return {
        tool: [
            *_composer_holders(
                await config.presets.compositions_of(tool, branches, readable_only=readable_composers_only)
            ),
            *_in_order(answers, [tool, *branches]),
        ]
        for tool, branches in tools.items()
    }


async def rename_holders_by_tool(
    tools: Mapping[str, Sequence[str]], config: JudgedConfig
) -> dict[str, list[ReferenceHolder]]:
    """Every live holder a rename of each tool in ``tools`` would strand in ``config``, keyed by that tool.

    ``tools`` maps each tool to its extension branches; the gather is
    :func:`_holders_by_tool` over the rename referees.
    """
    return await _holders_by_tool(tools, config, instance.app.tools.rename_referees())


async def rename_holders(name: str, branches: Sequence[str], config: JudgedConfig) -> list[ReferenceHolder]:
    """Every live holder a rename of ``name`` and its ``branches`` would strand (:func:`rename_holders_by_tool`)."""
    return (await rename_holders_by_tool({name: branches}, config))[name]


async def delete_holders(removed: Sequence[str], config: JudgedConfig) -> list[ReferenceHolder]:
    """Every live holder a delete removing ``removed`` would strand in ``config``.

    ``removed`` is what :func:`removed_by_delete` answers: empty, or the preset then each
    extension branch bound off it. The gather is :func:`_holders_by_tool` over the delete referees.
    The delete of a preset whose own active body the walk cannot read clears that body, so its
    composer holders are the readable bodies' alone; any other delete fails on the first body the
    walk cannot read.
    """
    tools = {removed[0]: removed[1:]} if removed else {}
    clears_unreadable = bool(removed) and await config.presets.is_unreadable(removed[0])
    by_tool = await _holders_by_tool(
        tools, config, instance.app.tools.delete_referees(), readable_composers_only=clears_unreadable
    )
    return [holder for holders in by_tool.values() for holder in holders]


async def dropped_branch_holders(name: str, dropped: Sequence[str]) -> list[ReferenceHolder]:
    """The other stored presets, the hooks and the schedules that use one of ``dropped``, branches of preset ``name``.

    A stored preset body the walk cannot read fails it.
    """
    from tai42_skeleton.app.tool_referees import AUTOMATION_TOOL_REFEREES

    presets = await StoredPresets.read()
    composed_by = {
        composer: held
        for composer, composed in (await presets.compositions_of(name, dropped)).items()
        if (held := [branch for branch in composed if branch in dropped])
    }
    answers = await _asked_once(AUTOMATION_TOOL_REFEREES, dropped)
    return [*_composer_holders(composed_by), *_in_order(answers, dropped)]


async def served_names(kind: str, names: Sequence[str]) -> dict[str, list[str]]:
    """The tool names served under each of ``kind``'s records ``names``; a record that serves none is absent."""
    if kind == PRESET_KIND.key:
        return {name: served for name in names if (served := await removed_by_delete(name))}
    if kind == CUSTOM_CONNECTOR_KIND.key:
        return await _served_by_connectors(names)
    return {}


async def _served_by_connectors(connector_ids: Sequence[str]) -> dict[str, list[str]]:
    # The connector's delete reads this module.
    from tai42_skeleton.connectors.custom.delete import kept_tool_names
    from tai42_skeleton.connectors.custom.store import read_custom_connector

    served: dict[str, list[str]] = {}
    for connector_id in connector_ids:
        record = await read_custom_connector(connector_id)
        if record is not None and (names := await kept_tool_names(record)):
            served[connector_id] = names
    return served


async def _served_tool_holders(served: Collection[str]) -> dict[str, list[ReferenceHolder]]:
    """Every live holder of each tool in ``served`` and its branches there, keyed by the tool.

    A tool's holders are the presets built over it or one of those branches, then everything else
    :func:`_holders_by_tool` names; a preset that both is built over them and composes them is listed once.
    """
    tools: dict[str, list[str]] = {}
    for name in served:
        base = instance.app.tools.base_of(name)
        branches = tools.setdefault(base, [])
        if name != base:
            branches.append(name)
    config = await JudgedConfig.live("account_end")
    clears_unreadable = any([await config.presets.is_unreadable(tool) for tool in tools])
    by_tool = await _holders_by_tool(
        tools, config, instance.app.tools.delete_referees(), readable_composers_only=clears_unreadable
    )
    holders: dict[str, list[ReferenceHolder]] = {}
    for tool, branches in tools.items():
        holders[tool] = built_over_first((tool, *branches), config.presets, by_tool[tool])
    return holders


async def account_end_holders(
    removed: Sequence[RemovedNames], own: Collection[tuple[str, str]]
) -> dict[tuple[str, str], list[ReferenceHolder]]:
    """What depends on each thing an account's end removes, as the caller may read it, by ``(kind, name)``.

    The referees of each kind are asked once for every name of it, and the holders of a tool served
    under a thing are the thing's (:func:`_served_tool_holders`). ``own`` is the ``(kind, name)`` of
    every record the account owns, which is no holder: only others' are. A thing nothing depends on
    is absent.
    """
    gathered: dict[tuple[str, str], list[ReferenceHolder]] = {}
    for group in removed:
        by_name = await holders_by_name(instance.app.tools.delete_referees(kind=group.kind), group.names)
        gathered.update({(group.kind, name): holders for name, holders in by_name.items()})
    served = {(group.kind, name): tools for group in removed for name, tools in group.served_names.items()}
    if served:
        by_tool = await _served_tool_holders([name for names in served.values() for name in names])
        for thing, names in served.items():
            gathered[thing].extend(holder for name in names for holder in by_tool.get(name, []))
    others = {
        thing: [holder for holder in holders if (holder.owned_kind, holder.name) not in own]
        for thing, holders in gathered.items()
    }
    depended_on = [thing for thing, holders in others.items() if holders]
    views = await caller_views([others[thing] for thing in depended_on], record_of=_record_of, count_row=_count_holder)
    return {thing: view.rows for thing, view in zip(depended_on, views, strict=True)}


async def detach_holders(state: str, template: str) -> list[ReferenceHolder]:
    """Every live binding that still names ``template`` on ``state``, from every detach referee."""
    holders: list[ReferenceHolder] = []
    for referee in instance.app.tools.detach_referees():
        holders.extend(checked_holders(referee, await referee(state, template)))
    return holders


def _record_of(holder: ReferenceHolder) -> NamedRecord:
    return NamedRecord(kind=holder.kind, tag=holder.tag, name=holder.name, owned_kind=holder.owned_kind)


def _count_holder(withheld: WithheldRecords) -> ReferenceHolder:
    """The holder standing for the withheld ones of a kind; it names nothing: its ``name`` is the tag."""
    return ReferenceHolder(
        kind=withheld.kind,
        tag=withheld.tag,
        name=withheld.tag,
        locator={"count": withheld.count},
        summary=f"{withheld.kind}: {withheld.text}",
    )


async def holders_view(holders: Sequence[ReferenceHolder]) -> CallerView[ReferenceHolder]:
    """``holders`` as the acting caller may read them: those outside its reach are one count holder per kind."""
    return await caller_view(holders, record_of=_record_of, count_row=_count_holder)


async def holders_refusal(head: str, holders: Sequence[ReferenceHolder], tail: str) -> ConflictError:
    """The 409 a gate raises over the caller's view of ``holders``: ``head``, one line per holder, then what to do.

    ``tail`` is what clears the refusal (``"remove those references first"``). When every
    holder is withheld from the caller, it reads who can do that; when some are, it reads that
    the others need someone with access to their tags, or their owners. The view's holders ride
    in ``extra``.
    """
    view = await holders_view(holders)
    lines = "\n".join(f"- {holder.summary}" for holder in view.rows)
    return ConflictError(
        f"{head} — held by:\n{lines}\n{view.clearing(tail)}",
        extra={"holders": [holder.model_dump() for holder in view.rows]},
    )


async def used_by_refusal(used: Sequence[tuple[str, Sequence[ReferenceHolder]]]) -> ConflictError:
    """The 409 of a write that would take away things still used: each ``(thing, holders)`` of ``used``, in order.

    Each thing is told as ``<thing> is used by:`` and one line per holder, as the caller may read them; the
    caller's view of them all rides in ``extra``.
    """
    every = [holder for _thing, holders in used for holder in holders]
    view, *views = await caller_views(
        [every, *(holders for _thing, holders in used)], record_of=_record_of, count_row=_count_holder
    )
    told = [
        "\n".join([f"{thing} is used by:", *(f"- {holder.summary}" for holder in of_thing.rows)])
        for (thing, _holders), of_thing in zip(used, views, strict=True)
    ]
    return ConflictError("\n".join(told), extra={"holders": [holder.model_dump() for holder in view.rows]})


async def holders_preview(action: str, holders: Sequence[ReferenceHolder]) -> dict[str, Any]:
    """A preview door's answer: ``action`` and the caller's view of ``holders`` (:func:`holders_refusal`'s view)."""
    return {"action": action, "holders": [holder.model_dump() for holder in (await holders_view(holders)).rows]}
