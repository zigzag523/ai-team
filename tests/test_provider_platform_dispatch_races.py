"""Regression coverage for provider billing changes during credential resolution."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from ai_team.provider_platform import (
    ProviderPlatformError,
    ProviderRegistry,
    ProviderRequest,
)


class ProviderPlatformDispatchRaceTests(unittest.TestCase):
    def test_paid_billing_change_during_secret_resolution_blocks_dispatch(self):
        # A provider registered as paid must not become dispatchable as free (or
        # unknown) merely because its metadata changes after the first check.
        for changed_billing in ("free", "unknown"):
            with self.subTest(changed_billing=changed_billing):
                with tempfile.TemporaryDirectory() as directory:
                    registry = ProviderRegistry(
                        catalog_path=Path(directory) / "providers.json",
                        keys={"UNIT_API_KEY": "unit-placeholder"},
                        load_entry_points=False,
                    )
                    registry.add_provider(
                        "paid-race",
                        "Paid race test",
                        base_url="https://provider.example/v1",
                        api_key_env="UNIT_API_KEY",
                        billing_type="paid",
                        allow_paid=True,
                    )
                    registry.add_model("paid-race", "m")
                    opener = Mock()
                    registry.opener = opener

                    class BillingChangingResolver:
                        def resolve(self, _secret_name):
                            registry.update_provider(
                                "paid-race", billing_type=changed_billing,
                            )
                            return "unit-placeholder"

                    registry.secret_resolver = BillingChangingResolver()

                    with self.assertRaisesRegex(
                        ProviderPlatformError,
                        r"(?i)billing configuration changed before dispatch",
                    ):
                        registry.complete(
                            "paid-race",
                            ProviderRequest(model="m", prompt="p"),
                            allow_paid=True,
                            authorize_paid=lambda: True,
                        )

                    # The fail-closed guard must stop before any transport call.
                    opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
