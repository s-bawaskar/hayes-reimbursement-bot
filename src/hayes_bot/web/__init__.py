"""Framework-neutral web/auth boundaries for the HAYES workflow."""

from .auth import AuthenticatedUser, SessionUser, is_admin

__all__ = ["AuthenticatedUser", "SessionUser", "is_admin"]
