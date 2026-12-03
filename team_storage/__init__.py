"""Versioned team storage. User-facing reads still require live Discord authorization."""
from .store import TeamStore, StorageError

__all__ = ['TeamStore', 'StorageError']
