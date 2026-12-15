"""Agent test doubles: in-memory providers and an isolated window configuration."""
from pathlib import Path

from bandscope.agent.credentials import _validate
from bandscope.agent.sessions import SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.ui.agent_config import AgentConfig


class MemoryStore:
    """ProviderStore stand-in with the same interface and no Credential Manager."""

    def __init__(self):
        self.items = {}
        self.order = []
        self.active = None

    def list(self):
        providers = [self.items[key] for key in self.order if key in self.items]
        ids = {provider.id for provider in providers}
        return providers, (self.active if self.active in ids else (providers[0].id if providers else None))

    def get(self, provider_id):
        return self.items.get(provider_id)

    def save(self, provider, *, active=None):
        _validate(provider)
        if provider.id not in self.order:
            self.order.append(provider.id)
        self.items[provider.id] = provider
        if active is not None:
            self.active = active
        elif self.active not in self.order:
            self.active = self.order[0]

    def set_active(self, provider_id):
        if provider_id not in self.order:
            raise ValueError("Unknown provider id")
        self.active = provider_id

    def delete(self, provider_id):
        self.items.pop(provider_id, None)
        if provider_id in self.order:
            self.order.remove(provider_id)
        if self.active == provider_id:
            self.active = self.order[0] if self.order else None


def isolated_agent(window, root, *, store=None):
    """Give a test window its own providers and sessions."""
    config = AgentConfig(window.settings, store=store or MemoryStore(),
                         sessions=SessionStore(Path(root) / "sessions"),
                         skill_store=SkillStore(Path(root) / "skills"))
    window._agent_config = config
    return config
