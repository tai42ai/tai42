"""One holder gather per action, shared by the action's gate and its preview.

A gate refuses on exactly the holders its preview door reports, because both read the same
gather. Every gather only reads: a referee answers holders and changes nothing. A gather judges
one configuration (:class:`JudgedConfig`). A rename and a delete read one gather
(:func:`_holders_by_tool`): the other stored presets composing the tool, then one configuration
holder set (:func:`configuration_holders`) — the settings calling a tool and the tool-extensions
map extending it, the gather's own legs over the configuration, then every referee registered on
the action's seam. A stored preset body the reference walk cannot read fails the gather with its
500, except in the delete of a preset whose own body the walk cannot read: that delete is the
door that clears such a body, so of the composers only the readable ones hold it. The refusal and the
preview render the caller's view: a holder the caller may not read — under a feature tag the
caller's role may not read, or a record of an owned kind outside the caller's reach — is shown
as a count, never by name.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.tools import ReferenceHolder, ToolDeleteReferee, ToolRenameReferee

from tai42_skeleton.app import instance
from tai42_skeleton.operations import reference_graph
from tai42_skeleton.operations.caller_view import CallerView, NamedRecord, WithheldRecords, caller_view
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.reference_check import RegistryReference
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.template.referee_answers import checked_holders, is_holder_list, referee_name
from tai42_skeleton.template.stored_refs import StoredRefSetting
from tai42_skeleton.tools import holder_kinds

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
            "a dict from asked tool names to lists of ReferenceHolder"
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
    config write judges the write's candidate. :meth:`build` walks the settings once; a settings
    value the platform cannot read raises there.
    """

    presets: StoredPresets
    settings_references: Sequence[tuple[StoredRefSetting, Sequence[RegistryReference]]]
    tool_extensions: Mapping[str, Sequence[Any]]

    @classmethod
    async def build(
        cls, presets: StoredPresets, env: Mapping[str, str], tool_extensions: Mapping[str, Sequence[Any]]
    ) -> JudgedConfig:
        """Over ``presets``, the settings ``env`` gives walked now, and ``tool_extensions``."""
        walked = await reference_graph.settings_references(env)
        return cls(
            presets=presets,
            settings_references=tuple((setting, tuple(refs)) for setting, refs in walked),
            tool_extensions=tool_extensions,
        )

    @classmethod
    async def live(cls, op_name: str) -> JudgedConfig:
        """The stored presets, the deployment's settings judged for ``op_name`` and the live manifest's map."""
        from tai42_skeleton.config.service import ConfigService

        presets = await StoredPresets.read()
        env = await ConfigService.from_app().read_deployment_settings(op_name)
        return await cls.build(presets, env, instance.app.admin.live_manifest_typed.tool_extensions)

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


async def _composer_holders(tool: str, presets: StoredPresets, *, readable_only: bool) -> list[ReferenceHolder]:
    """One preset holder per OTHER stored preset composing ``tool`` or a branch of it (``compositions_of``)."""
    return [
        holder_kinds.PRESET.holder(
            name=composer, summary=f"preset {composer!r} composes {', '.join(repr(name) for name in composed)}"
        )
        for composer, composed in (await presets.compositions_of(tool, readable_only=readable_only)).items()
    ]


async def _holders_by_tool(
    tools: Mapping[str, Sequence[str]],
    config: JudgedConfig,
    referees: Sequence[_ByNameReferee],
    *,
    readable_composers_only: bool = False,
) -> dict[str, list[ReferenceHolder]]:
    """Every live holder in ``config`` of each tool in ``tools`` or one of its branches, keyed by that tool.

    ``tools`` maps each tool to the extension branches bound off it. A tool's holders are the
    OTHER presets in ``config`` whose active body composes the tool or one of its branches (with
    ``readable_composers_only``, among the bodies the walk can read), then the
    :func:`configuration_holders` of the tool and its branches over ``referees``, which are asked
    once for every name together, even when ``tools`` is empty.
    """
    names = list(dict.fromkeys(name for tool, branches in tools.items() for name in (tool, *branches)))
    answers = await configuration_holders(names, config, referees)
    return {
        tool: [
            *await _composer_holders(tool, config.presets, readable_only=readable_composers_only),
            *_in_order(answers, [tool, *branches]),
        ]
        for tool, branches in tools.items()
    }


async def rename_holders_by_tool(
    tools: Mapping[str, Sequence[str]], config: JudgedConfig
) -> dict[str, list[ReferenceHolder]]:
    """Every live holder a rename of each tool in ``tools`` would strand in ``config``, keyed by that tool.

    ``tools`` maps each tool to the extension branches bound off it; the gather is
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


async def _holders_view(holders: Sequence[ReferenceHolder]) -> CallerView[ReferenceHolder]:
    return await caller_view(holders, record_of=_record_of, count_row=_count_holder)


async def holders_refusal(head: str, holders: Sequence[ReferenceHolder], tail: str) -> ConflictError:
    """The 409 a gate raises over the caller's view of ``holders``: ``head``, one line per holder, then what to do.

    ``tail`` is what clears the refusal (``"remove those references first"``). When every
    holder is withheld from the caller, it reads who can do that; when some are, it reads that
    the others need someone with access to their tags, or their owners. The view's holders ride
    in ``extra``.
    """
    view = await _holders_view(holders)
    lines = "\n".join(f"- {holder.summary}" for holder in view.rows)
    return ConflictError(
        f"{head} — held by:\n{lines}\n{view.clearing(tail)}",
        extra={"holders": [holder.model_dump() for holder in view.rows]},
    )


async def holders_preview(action: str, holders: Sequence[ReferenceHolder]) -> dict[str, Any]:
    """A preview door's answer: ``action`` and the caller's view of ``holders`` (:func:`holders_refusal`'s view)."""
    return {"action": action, "holders": [holder.model_dump() for holder in (await _holders_view(holders)).rows]}
