"""A test that is held back to dry-run by the go-live gate fails, unless it says it expects that.

Without this a test that means to run live can pass while doing nothing (22 did, in decisions-tuning). Every drop of the
gate goes through `Ctx.held_back`; conftest records the calls and fails the test unless it is marked
`@pytest.mark.expects_dry_run`. Only drops inside the pytest process are seen, not those of a daemon subprocess.
"""
DROPS: list = []
MARK = "expects_dry_run"


def install(ctx_class) -> None:
    """Record every time the go-live gate holds a test back to dry-run."""
    if getattr(ctx_class.held_back, "_recorded", False):
        return
    real = ctx_class.held_back

    def held_back(self, cfg, verdict):
        DROPS.append(verdict.why)
        return real(self, cfg, verdict)

    held_back._recorded = True
    ctx_class.held_back = held_back


def complaint(drops: list) -> str:
    """The failure message for a test that did not run live without saying so."""
    return ("the go-live gate held this test back to dry-run, so it did not run live: " + "; ".join(sorted(set(drops)))
            + f"\nIf the test expects that, mark it @pytest.mark.{MARK}")
