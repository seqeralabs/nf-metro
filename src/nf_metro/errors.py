"""Common base for the errors nf-metro's public API can raise.

:func:`nf_metro.render_string` and :func:`nf_metro.prepare_graph` propagate the
pipeline's typed parse- and layout-time errors rather than wrapping them (the
CLI does that wrapping into ``click.ClickException`` for its own surface). An
embedder that wants one ``except`` clause covering "nf-metro rejected this
input or layout" - without enumerating every specific error type - can catch
this base instead. Each specific error remains individually catchable and
keeps its other base too (most are also :class:`ValueError`, since they
describe an actionable problem with the input), so an ``except ValueError``
or ``except SomeSpecificError`` call site catches exactly what it did before.

This module imports nothing from the package, so every layout plan can raise
:class:`PlanError` and :class:`PlanMisuseError` from here without a cycle.
"""

from __future__ import annotations

from functools import partial
from typing import Any, ClassVar


class NfMetroError(Exception):
    """Base class for nf-metro's parse- and layout-time authoring/engine errors.

    Every error :func:`~nf_metro.render_string` and
    :func:`~nf_metro.prepare_graph` can raise for a parse failure or a layout
    authoring/invariant problem subclasses this. See the ``prepare_graph``
    docstring for the exhaustive list and when each is raised.
    """


class UnknownInactiveLineError(NfMetroError, ValueError):
    """A render requested inactive lines that the map does not define.

    Raised when an ID passed to the ``--inactive-lines`` option (or the
    ``inactive_line_ids`` render config) names no ``%%metro line:`` in the graph.
    """


class EmptyGraphError(NfMetroError, ValueError):
    """No station survived parsing, so there is nothing to lay out or draw."""


class PlanError(NfMetroError):
    """A layout plan cannot decide a map that parsed.

    *plan* names the plan, *rule* what it cannot meet, and *subject* the ids
    (sections, nodes, lines) the rule is about.  Not a :class:`ValueError`.
    """

    default_plan: ClassVar[str] = ""

    def __init__(
        self,
        message: str,
        *,
        rule: str,
        subject: tuple[str, ...],
        plan: str = "",
    ) -> None:
        plan = plan or self.default_plan
        if not (plan and rule and subject):
            raise TypeError(f"{type(self).__name__} names a plan, a rule and a subject")
        super().__init__(message)
        self.message = message
        self.plan = plan
        self.rule = rule
        self.subject = subject

    def __str__(self) -> str:
        return f"{self.message} (rule: {self.rule}; subject: {', '.join(self.subject)})"

    # The default exception rebuild passes only ``args``, which omits the
    # keyword-only fields the constructor requires.
    def __reduce__(self) -> tuple[Any, ...]:
        rebuild = partial(
            type(self), plan=self.plan, rule=self.rule, subject=self.subject
        )
        return rebuild, (self.message,), self.__dict__


class PlanMisuseError(RuntimeError):
    """Engine code sealed or read a layout plan outside what the plan decided.

    A defect in the engine, not a map the plan cannot decide, so it is not an
    :class:`NfMetroError`.
    """
