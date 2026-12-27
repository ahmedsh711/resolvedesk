import resolvedesk_api
import resolvedesk_bank
import resolvedesk_core


def test_workspace_packages_expose_version() -> None:
    for pkg in (resolvedesk_core, resolvedesk_bank, resolvedesk_api):
        assert isinstance(pkg.__version__, str)
        assert pkg.__version__.strip() != ""
