"""DepAgent — test-guided Python dependency migration."""

__version__ = "0.1.0"

from depagent.agent import Agent
from depagent.config import Config
from depagent.llm import LLM
from depagent.tools import ALL_TOOLS

__all__ = ["ALL_TOOLS", "LLM", "Agent", "Config", "__version__"]
