"""The marks of a test module that runs the exec group scripts under a real shell.

The scripts' ``/proc`` scan reads every process of the exec's user that started after the exec's
wrapper, as it does inside the exec's own container. On a shared host that set holds strangers'
processes too, so these modules run only in a process namespace of their own: a container, with
``TAI42_KIT_PROCESS_NAMESPACE=1`` set; selected without it, each test fails naming the variable.
"""

from __future__ import annotations

import pytest

PROCESS_NAMESPACE_MARKS = [pytest.mark.process_namespace, pytest.mark.usefixtures("own_process_namespace")]
