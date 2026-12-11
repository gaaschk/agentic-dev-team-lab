"""One bounded retry for a recoverable agent failure, with a run-local preference."""

import sys


class RetryableAgentError(SystemExit):
    """A transport or response failure, not a blocker or an approval decision."""


class CreditsUnavailable(SystemExit):
    """The router returned HTTP 402; credit replenishment may still be pending."""


class EmptyModelResponse(RetryableAgentError):
    """The provider replied but returned no usable text artifact."""


class TransientTimeout(RetryableAgentError):
    """A model/network timeout: the only failure the operations agent may
    retry automatically, and only for a stage explicitly marked safe to repeat."""


class LocalInferenceTimeout(TransientTimeout):
    """The native client timed out waiting for its response, not an HTTP 504."""


class RunStopped(SystemExit):
    """A person pressed Stop. Never retried, and never swallowed by a catch-all
    that keeps the run going: re-raise it wherever SystemExit is caught."""


class AgentRetry:
    def __init__(self, *, prompt=None, emit=None, auto_retries=0, ask_again=False):
        self.retry_all = False
        # ask_again: after a failed retry, consult the prompt again instead of
        # ending the run. For an autonomous decider that chooses how many
        # retries a failure is worth; interactive runs keep one retry.
        self.ask_again = ask_again
        self.prompt = prompt
        self.emit = emit or (lambda text: print(text, file=sys.stderr))
        self.auto_retries_left = auto_retries

    def run(self, stage, attempt, *, stopped=None, auto_retryable=False):
        """Run a safe operation; the operations agent may silently retry a
        timeout on a stage marked safe to repeat, spending from a budget
        shared across the whole run. Anything else recoverable (malformed
        output, HTTP errors) only asks a human."""
        try:
            return attempt(None)
        except RetryableAgentError as failure:
            self.emit(str(failure))
            if auto_retryable and self.auto_retries_left > 0 and isinstance(failure, TransientTimeout):
                self.auto_retries_left -= 1
                self.emit(f"[operations] {stage} timed out. Auto-retrying "
                           f"({self.auto_retries_left} automatic retries left this run).")
                try:
                    return attempt(failure)
                except RetryableAgentError as retry_failure:
                    failure = retry_failure
                    self.emit(str(failure))
            while True:
                if self.ask_again or not self.retry_all:
                    while True:
                        try:
                            choice = (self.prompt or input)(
                                f"{stage} failed. [r] Retry once, [a] Retry all for this run, "
                                "[s] Stop (default): "
                            ).strip().lower()
                        except EOFError:
                            choice = ""
                        if choice in {"r", "y", "a", "s", "n", ""}:
                            break
                    if choice in {"s", "n", ""}:
                        raise SystemExit(stopped or f"Stopped. {stage} not retried.") from None
                    self.retry_all = choice == "a"
                self.emit(f"Retrying {stage} (one retry).")
                try:
                    return attempt(failure)
                except RetryableAgentError as retry_failure:
                    if not self.ask_again:
                        raise
                    failure = retry_failure
                    self.emit(str(failure))
