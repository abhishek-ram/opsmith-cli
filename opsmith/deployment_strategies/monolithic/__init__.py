"""The built-in strategy: every service and every infrastructure dependency on one machine.

``strategy.py`` holds the strategy itself, which composes the shared steps in ``base.py``.
``bindings.py`` says what the configuration's references resolve to on that one machine, and
``compose.py`` renders the compose stack that runs there. The bindings are apart from the strategy
so that the renderer, which the strategy imports, can import them without importing a module that
is still being loaded.
"""

from opsmith.deployment_strategies.monolithic.strategy import (
    MonolithicDeploymentStrategy,
)

__all__ = ["MonolithicDeploymentStrategy"]
