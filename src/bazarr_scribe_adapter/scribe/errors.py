"""Distinguish local failures from requests that may already have incurred a charge."""


class ScribeError(Exception):
    """A safe, short description of a failed transcription or review condition."""


class NotSubmitted(ScribeError):
    """Preflight failed or ElevenLabs explicitly refused to accept the job."""
