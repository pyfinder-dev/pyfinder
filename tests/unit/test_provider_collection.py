"""Offline tests for configured independent observation collection."""

import atexit
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock


_PARAMWS_LOG_DIRECTORY = tempfile.TemporaryDirectory(
    prefix="pyfinder-provider-collection-unit-"
)
atexit.register(_PARAMWS_LOG_DIRECTORY.cleanup)
_original_paramws_log_file = os.environ.get("PARAMWS_LOG_FILE")
os.environ["PARAMWS_LOG_FILE"] = str(
    Path(_PARAMWS_LOG_DIRECTORY.name) / "paramws.log"
)
try:
    from pyfinder import finderexec, findermanager
    from pyfinder.eventcontext import EventContext
    from pyfinder.pyfinderconfig import (
        EMSC_FELT_REPORT_SERVICE,
        ESM_SHAKEMAP_SERVICE,
        RRSM_PEAK_MOTION_SERVICE,
        USGS_SHAKEMAP_SERVICE,
        USGS_DYFI_SERVICE,
    )
finally:
    if _original_paramws_log_file is None:
        os.environ.pop("PARAMWS_LOG_FILE", None)
    else:
        os.environ["PARAMWS_LOG_FILE"] = _original_paramws_log_file


EVENT_ID = "provider-event"


class ProviderEvent:
    """Small complete public provider event model."""

    def __init__(self, *, event_id=EVENT_ID, latitude=46.2, longitude=7.3,
                 origin_time="2026-08-10T08:15:30.250000Z"):
        self.event_id = event_id
        self.latitude = latitude
        self.longitude = longitude
        self.origin_time = origin_time

    def get_event_id(self):
        return self.event_id

    def get_latitude(self):
        return self.latitude

    def get_longitude(self):
        return self.longitude

    def get_magnitude(self):
        return 5.6

    def get_depth(self):
        return 10.0

    def get_origin_time(self):
        return self.origin_time

    def get_magnitude_type(self):
        return "Mw"


class ProviderCollectionTests(unittest.TestCase):
    def manager(self, *, enabled=None, priority=None, entry_kind=None,
                event_context=None):
        manager = object.__new__(findermanager.FinDerManager)
        manager.options = {"use_library": False}
        manager.configuration = {
            "general": {
                "services-enabled": (
                    [ESM_SHAKEMAP_SERVICE, RRSM_PEAK_MOTION_SERVICE]
                    if enabled is None else list(enabled)
                ),
                "services-priority": (
                    [
                        ESM_SHAKEMAP_SERVICE,
                        RRSM_PEAK_MOTION_SERVICE,
                        EMSC_FELT_REPORT_SERVICE,
                    ]
                    if priority is None else list(priority)
                ),
                "component-selection": "maximum-all",
            }
        }
        manager.finder_configuration_name = "offline"
        manager.finder_configuration = {"DATA_FOLDER": "offline"}
        manager.metadata = {}
        manager.logger = mock.Mock()
        manager.entry_kind = (
            findermanager.FinDerManager.ON_DEMAND
            if entry_kind is None else entry_kind
        )
        manager.event_context = event_context
        manager.context_diagnostic = None
        return manager

    @staticmethod
    def usable_result(service_name, *, code=200, event=None, value=None):
        event = ProviderEvent() if event is None else event
        value = object() if value is None else value
        if service_name == ESM_SHAKEMAP_SERVICE:
            return code, event, {"station_amplitudes": value}
        return code, event, {"peak_motion": value}

    @staticmethod
    def usgs_event(*, canonical_id="us-query", aliases=None, magnitude=5.6):
        # Use the dependency's real public event model, including its native
        # epoch-millisecond timestamp and optional ComCat alias field.
        from paramws.clients import ShakeMapEventData

        return ShakeMapEventData(
            {
                "id": canonical_id,
                "ids": aliases,
                "time": 1675646278250,
                "lat": 37.2,
                "lon": 37.1,
                "depth": 10,
                "mag": magnitude,
                "magType": "mww",
            }
        )

    @staticmethod
    def usgs_association():
        return SimpleNamespace(source_id=EVENT_ID, usgs_id="us-query", misfit=0.07)

    def test_disabled_usgs_does_not_map_or_query(self):
        manager = self.manager(enabled=[])
        with (
            mock.patch.object(findermanager, "EventIDMapper") as mapper,
            mock.patch.object(findermanager, "USGSComCatClient") as client,
        ):
            self.assertEqual(manager._acquire_enabled_providers(EVENT_ID), {})
        mapper.assert_not_called()
        client.assert_not_called()

    def test_alert_distinguishes_observations_failures_and_partial_requests(self):
        manager = self.manager(enabled=[
            ESM_SHAKEMAP_SERVICE, RRSM_PEAK_MOTION_SERVICE,
            EMSC_FELT_REPORT_SERVICE, USGS_SHAKEMAP_SERVICE, USGS_DYFI_SERVICE,
        ])
        station = {"source": USGS_SHAKEMAP_SERVICE, "station": "STA"}
        observations = {
            ESM_SHAKEMAP_SERVICE: [],
            RRSM_PEAK_MOTION_SERVICE: [{"source": RRSM_PEAK_MOTION_SERVICE}],
            USGS_SHAKEMAP_SERVICE: [station, dict(station, station="STB")],
        }
        with (
            mock.patch.object(findermanager, "ESMShakeMapClient") as esm,
            mock.patch.object(findermanager, "RRSMPeakMotionClient") as rrsm,
            mock.patch.object(findermanager, "EMSCFeltReportClient") as felt,
            mock.patch.object(findermanager, "EventIDMapper") as mapper,
            mock.patch.object(findermanager, "USGSComCatClient") as usgs,
            mock.patch.object(
                manager, "_normalize_provider",
                side_effect=lambda service, context, data: observations[service],
            ),
            # Stop before execution. Counts describe each service before merging.
            mock.patch.object(manager, "_merge_available_results", return_value=[]),
        ):
            esm.return_value.query.return_value = self.usable_result(ESM_SHAKEMAP_SERVICE)
            rrsm.return_value.query.return_value = self.usable_result(
                RRSM_PEAK_MOTION_SERVICE, code=503,
            )
            felt.return_value.query.side_effect = RuntimeError("private diagnostic")
            mapper.return_value.resolve.return_value = self.usgs_association()
            usgs.return_value.query.return_value = (
                200, self.usgs_event(), {"shakemap": object(), "dyfi": None},
            )
            manager.process_event(EVENT_ID)

        context = manager.alert_event_context()
        summary = context["service_summary"]
        self.assertEqual({service: row["status"] for service, row in summary.items()}, {
            ESM_SHAKEMAP_SERVICE: "empty",
            RRSM_PEAK_MOTION_SERVICE: "partial",
            EMSC_FELT_REPORT_SERVICE: "failed",
            USGS_SHAKEMAP_SERVICE: "success",
            USGS_DYFI_SERVICE: "failed",
        })
        self.assertEqual(summary[ESM_SHAKEMAP_SERVICE]["normalized_count"], 0)
        self.assertEqual(summary[RRSM_PEAK_MOTION_SERVICE]["status_code"], 503)
        self.assertEqual(summary[USGS_SHAKEMAP_SERVICE]["normalized_count"], 2)
        self.assertNotIn("private diagnostic", json.dumps(context))

    def test_alert_before_finder_excludes_mismatched_context_and_stale_results(self):
        alert_context = EventContext.from_provider_model(
            ProviderEvent(), requested_event_id=EVENT_ID,
        )
        manager = self.manager(
            enabled=[ESM_SHAKEMAP_SERVICE],
            entry_kind=findermanager.FinDerManager.ALERT_BACKED,
            event_context=alert_context,
        )
        with (
            mock.patch.object(findermanager, "ESMShakeMapClient") as esm,
            mock.patch.object(manager, "_normalize_provider", return_value=[]),
        ):
            esm.return_value.query.return_value = self.usable_result(ESM_SHAKEMAP_SERVICE)
            self.assertIsNone(manager.process_event(EVENT_ID))
            first = manager.alert_event_context()
            self.assertEqual(first["event_id"], EVENT_ID)
            self.assertEqual(first["latitude"], alert_context.get_latitude())
            self.assertEqual(first["service_summary"][ESM_SHAKEMAP_SERVICE]["status"], "empty")
            self.assertIsNone(manager.process_event("another-event"))
            second = manager.alert_event_context()
            esm.return_value.query.assert_called_once()
        self.assertNotIn("latitude", second)
        summary = second["service_summary"]
        self.assertEqual(summary[ESM_SHAKEMAP_SERVICE]["status"], "not_contacted")
        self.assertIsNone(summary[ESM_SHAKEMAP_SERVICE]["normalized_count"])
        self.assertEqual(summary[USGS_DYFI_SERVICE]["status"], "disabled")

    def test_both_usgs_products_share_mapping_and_preserve_original_identity(self):
        manager = self.manager(
            enabled=[
                USGS_SHAKEMAP_SERVICE,
                ESM_SHAKEMAP_SERVICE,
                USGS_DYFI_SERVICE,
            ]
        )
        stations, felt = object(), object()
        event = self.usgs_event(
            canonical_id="ci-canonical", aliases=",us-query,ci-canonical,"
        )
        with (
            mock.patch.object(findermanager, "EventIDMapper") as mapper,
            mock.patch.object(findermanager, "USGSComCatClient") as client,
            mock.patch.object(findermanager, "ESMShakeMapClient") as esm,
        ):
            mapper.return_value.resolve.return_value = self.usgs_association()
            client.return_value.query.return_value = (
                200,
                event,
                {"shakemap": stations, "dyfi": felt},
            )
            esm.return_value.query.return_value = self.usable_result(
                ESM_SHAKEMAP_SERVICE
            )
            acquired = manager._acquire_enabled_providers(EVENT_ID)

        mapper.return_value.resolve.assert_called_once_with(EVENT_ID)
        client.return_value.query.assert_called_once_with(event_id="us-query")
        esm.return_value.query.assert_called_once_with(event_id=EVENT_ID)
        self.assertIs(acquired[USGS_SHAKEMAP_SERVICE]["scientific_value"], stations)
        self.assertIs(acquired[USGS_DYFI_SERVICE]["scientific_value"], felt)
        context = acquired[USGS_SHAKEMAP_SERVICE]["event_context"]
        self.assertEqual(context.get_event_id(), EVENT_ID)
        self.assertEqual(context.get_origin_time(), "2023-02-06T01:17:58.250000Z")
        self.assertEqual(event.get_event_id(), "ci-canonical")
        outcome = acquired[USGS_DYFI_SERVICE]["outcome"]
        self.assertEqual(outcome["query_event_id"], "us-query")
        self.assertEqual(outcome["canonical_event_id"], "ci-canonical")
        self.assertEqual(outcome["workflow_event_id"], EVENT_ID)
        self.assertEqual(outcome["product"], "dyfi")
        manager._store_provider_outcomes(acquired)
        self.assertIs(manager.metadata["provider_outcomes"][USGS_DYFI_SERVICE], outcome)

    def test_usgs_context_preserves_workflow_handoff_in_both_modes(self):
        alert_context = EventContext.from_provider_model(
            ProviderEvent(),
            requested_event_id=EVENT_ID,
        )
        for mode in (
            findermanager.FinDerManager.ALERT_BACKED,
            findermanager.FinDerManager.ON_DEMAND,
        ):
            with self.subTest(mode=mode):
                manager = self.manager(
                    enabled=[USGS_DYFI_SERVICE],
                    priority=[USGS_DYFI_SERVICE],
                    entry_kind=mode,
                    event_context=(
                        alert_context
                        if mode == findermanager.FinDerManager.ALERT_BACKED
                        else None
                    ),
                )
                manager.metadata["current_delay"] = 15
                captured = []
                manager.evidence_callback = captured.append
                records = [
                    {
                        "network": "XX",
                        "station": "STA",
                        "location": "",
                        "channel": "HNE",
                        "source": USGS_DYFI_SERVICE,
                        "provider_unit": "MMI",
                        "provider_geometry": {"type": "Point", "coordinates": [37.1, 37.2]},
                        "coordinate_method": "provider_point",
                    }
                ]
                with (
                    mock.patch.object(findermanager, "EventIDMapper") as mapper,
                    mock.patch.object(findermanager, "USGSComCatClient") as client,
                    mock.patch.object(
                        manager, "_normalize_provider", return_value=records
                    ) as normalize,
                    mock.patch.object(finderexec, "FinDerExecutable") as executable,
                ):
                    mapper.return_value.resolve.return_value = self.usgs_association()
                    client.return_value.query.return_value = (
                        200,
                        self.usgs_event(),
                        {"dyfi": object()},
                    )
                    executable.return_value.execute.side_effect = RuntimeError(
                        "FinDer boundary"
                    )
                    with self.assertRaisesRegex(RuntimeError, "FinDer boundary"):
                        manager.process_event(EVENT_ID)

                executable.return_value.evidence_callback({})
                evidence = json.loads(captured[0]["event-context.json"])
                self.assertEqual(evidence["usgs_observations"], records)
                self.assertEqual(
                    evidence["usgs_provider_outcomes"][USGS_DYFI_SERVICE]["query_event_id"],
                    "us-query",
                )
                used_context = executable.return_value.execute.call_args.kwargs[
                    "event_data"
                ]
                self.assertEqual(used_context.get_event_id(), EVENT_ID)
                if mode == findermanager.FinDerManager.ALERT_BACKED:
                    self.assertIs(used_context, alert_context)
                else:
                    self.assertEqual(
                        used_context.get_origin_time(), "2023-02-06T01:17:58.250000Z"
                    )
                self.assertIs(normalize.call_args.args[1], used_context)
                self.assertEqual(
                    executable.return_value.execute.call_args.kwargs[
                        "augmented_event_id"
                    ],
                    "provider-event_t00015",
                )
                with mock.patch.object(findermanager, "ShakeMapExporter") as exporter:
                    exporter.return_value.export_all.return_value = {}
                    calculation_id, _files = manager.prepare_shakemap(object())
                self.assertEqual(calculation_id, "provider-event_t00015")

    def test_single_usgs_product_selects_only_that_product(self):
        for service, product in (
            (USGS_SHAKEMAP_SERVICE, "shakemap"),
            (USGS_DYFI_SERVICE, "dyfi"),
        ):
            with self.subTest(product=product):
                manager = self.manager(enabled=[service])
                with (
                    mock.patch.object(findermanager, "EventIDMapper") as mapper,
                    mock.patch.object(findermanager, "USGSComCatClient") as client,
                ):
                    mapper.return_value.resolve.return_value = self.usgs_association()
                    client.return_value.query.return_value = (
                        200,
                        self.usgs_event(),
                        {product: object()},
                    )
                    acquired = manager._acquire_enabled_providers(EVENT_ID)
                client.return_value.query.assert_called_once_with(
                    event_id="us-query", producttype=product
                )
                self.assertIsNotNone(acquired[service]["event_context"])

    def test_usgs_partial_product_survives_dependency_exception(self):
        manager = self.manager(enabled=[USGS_SHAKEMAP_SERVICE, USGS_DYFI_SERVICE])
        felt = object()
        with (
            mock.patch.object(findermanager, "EventIDMapper") as mapper,
            mock.patch.object(findermanager, "USGSComCatClient") as client,
        ):
            mapper.return_value.resolve.return_value = self.usgs_association()
            client.return_value.query.side_effect = TimeoutError(
                "station product timed out"
            )
            client.return_value.get_event_data.return_value = self.usgs_event()
            client.return_value.get_datasets.return_value = {
                "shakemap": None,
                "dyfi": felt,
            }
            acquired = manager._acquire_enabled_providers(EVENT_ID)
        self.assertIs(acquired[USGS_DYFI_SERVICE]["scientific_value"], felt)
        self.assertEqual(
            acquired[USGS_SHAKEMAP_SERVICE]["outcome"]["failure_kind"], "exception"
        )
        self.assertIn(
            "station product timed out",
            acquired[USGS_DYFI_SERVICE]["outcome"]["diagnostic"],
        )

    def test_unconfirmed_usgs_identity_cannot_supply_any_product(self):
        manager = self.manager(enabled=[USGS_SHAKEMAP_SERVICE, USGS_DYFI_SERVICE])
        with (
            mock.patch.object(findermanager, "EventIDMapper") as mapper,
            mock.patch.object(findermanager, "USGSComCatClient") as client,
        ):
            mapper.return_value.resolve.return_value = self.usgs_association()
            client.return_value.query.return_value = (
                200,
                self.usgs_event(canonical_id="other", aliases=",other,"),
                {"shakemap": object(), "dyfi": object()},
            )
            acquired = manager._acquire_enabled_providers(EVENT_ID)
        for result in acquired.values():
            self.assertIsNone(result["scientific_value"])
            self.assertIsNone(result["event_context"])
            self.assertEqual(result["outcome"]["failure_kind"], "identity-unconfirmed")

    def test_incomplete_usgs_metadata_preserves_identity_confirmed_observations(self):
        manager = self.manager(enabled=[USGS_SHAKEMAP_SERVICE])
        stations = object()
        with (
            mock.patch.object(findermanager, "EventIDMapper") as mapper,
            mock.patch.object(findermanager, "USGSComCatClient") as client,
        ):
            mapper.return_value.resolve.return_value = self.usgs_association()
            client.return_value.query.return_value = (
                200,
                self.usgs_event(magnitude=None),
                {"shakemap": stations},
            )
            result = manager._acquire_enabled_providers(EVENT_ID)[USGS_SHAKEMAP_SERVICE]
        self.assertIs(result["scientific_value"], stations)
        self.assertIsNone(result["event_context"])
        self.assertIn("magnitude", result["outcome"]["context_diagnostic"])

    def test_mapping_failure_is_isolated_and_later_attempt_can_resolve(self):
        manager = self.manager(enabled=[USGS_SHAKEMAP_SERVICE, ESM_SHAKEMAP_SERVICE])
        for reason in ("no_match", "timeout", "invalid_response", "ambiguous_response"):
            with (
                self.subTest(reason=reason),
                mock.patch.object(findermanager, "EventIDMapper") as mapper,
                mock.patch.object(findermanager, "USGSComCatClient") as client,
                mock.patch.object(findermanager, "ESMShakeMapClient") as esm,
            ):
                mapper.return_value.resolve.side_effect = [
                    findermanager.EventIDMappingError(
                        reason, "association unavailable"
                    ),
                    self.usgs_association(),
                ]
                esm.return_value.query.return_value = self.usable_result(
                    ESM_SHAKEMAP_SERVICE
                )
                client.return_value.query.return_value = (
                    200,
                    self.usgs_event(),
                    {"shakemap": object()},
                )
                first = manager._acquire_enabled_providers(EVENT_ID)
                client.assert_not_called()
                self.assertIsNotNone(first[ESM_SHAKEMAP_SERVICE]["scientific_value"])
                self.assertEqual(
                    first[USGS_SHAKEMAP_SERVICE]["outcome"]["failure_kind"],
                    "eventid-" + reason,
                )
                second = manager._acquire_enabled_providers(EVENT_ID)
                self.assertIsNotNone(second[USGS_SHAKEMAP_SERVICE]["scientific_value"])
                self.assertEqual(mapper.return_value.resolve.call_count, 2)

    def test_dispatch_uses_unique_enabled_membership_and_skips_unsupported(self):
        manager = self.manager(enabled=[
            RRSM_PEAK_MOTION_SERVICE,
            "unsupported",
            ESM_SHAKEMAP_SERVICE,
            RRSM_PEAK_MOTION_SERVICE,
        ])
        with mock.patch.object(
            findermanager, "RRSMPeakMotionClient"
        ) as rrsm_type, mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "EMSCFeltReportClient"
        ) as felt_type:
            rrsm_type.return_value.query.return_value = self.usable_result(
                RRSM_PEAK_MOTION_SERVICE
            )
            esm_type.return_value.query.return_value = self.usable_result(
                ESM_SHAKEMAP_SERVICE
            )

            acquired = manager._acquire_enabled_providers(EVENT_ID)

        self.assertEqual(
            list(acquired),
            [RRSM_PEAK_MOTION_SERVICE, ESM_SHAKEMAP_SERVICE],
        )
        rrsm_type.assert_called_once_with()
        esm_type.assert_called_once_with()
        rrsm_type.return_value.query.assert_called_once_with(event_id=EVENT_ID)
        esm_type.return_value.query.assert_called_once_with(event_id=EVENT_ID)
        felt_type.assert_not_called()
        manager.logger.critical.assert_called_once()

    def test_explicit_felt_uses_only_single_event_view_once(self):
        manager = self.manager(enabled=[EMSC_FELT_REPORT_SERVICE])
        multi_event_dataset = object()
        single_event_view = object()
        with mock.patch.object(
            findermanager, "EMSCFeltReportClient"
        ) as felt_type, mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "RRSMPeakMotionClient"
        ) as rrsm_type, mock.patch.object(
            manager,
            "_normalize_provider",
            return_value=[{"source": "EMSC"}],
        ) as normalize:
            client = felt_type.return_value
            client.query.return_value = (
                200,
                ProviderEvent(),
                {"felt_intensities": multi_event_dataset},
            )
            client.get_feltreports.return_value = single_event_view

            acquired = manager._acquire_enabled_providers(EVENT_ID)
            context = acquired[EMSC_FELT_REPORT_SERVICE]["event_context"]
            available = manager._normalize_acquired_providers(
                acquired,
                context,
                EVENT_ID,
            )
            manager._store_provider_outcomes(acquired)

        client.query.assert_called_once_with(event_id=EVENT_ID)
        client.get_feltreports.assert_called_once_with()
        esm_type.assert_not_called()
        rrsm_type.assert_not_called()
        self.assertIs(
            acquired[EMSC_FELT_REPORT_SERVICE]["scientific_value"],
            single_event_view,
        )
        self.assertIsNot(
            acquired[EMSC_FELT_REPORT_SERVICE]["scientific_value"],
            multi_event_dataset,
        )
        normalize.assert_called_once_with(
            EMSC_FELT_REPORT_SERVICE,
            context,
            single_event_view,
        )
        self.assertEqual(
            available,
            {EMSC_FELT_REPORT_SERVICE: [{"source": "EMSC"}]},
        )
        outcome = manager.metadata["provider_outcomes"][
            EMSC_FELT_REPORT_SERVICE
        ]
        self.assertEqual(
            set(outcome),
            {
                "status_code",
                "normalized_count",
                "failure_kind",
                "diagnostic",
                "event_context_usable",
                "context_diagnostic",
            },
        )
        self.assertEqual(outcome["normalized_count"], 1)

    def test_felt_only_records_reach_merger_and_downstream_boundary(self):
        manager = self.manager(enabled=[EMSC_FELT_REPORT_SERVICE])
        felt_provider = object()
        felt_records = [{"source": "EMSC"}]
        with mock.patch.object(
            findermanager, "EMSCFeltReportClient"
        ) as felt_type, mock.patch.object(
            manager,
            "_normalize_provider",
            return_value=felt_records,
        ), mock.patch.object(
            manager,
            "_merge_available_results",
            wraps=manager._merge_available_results,
        ) as handoff, mock.patch.object(
            findermanager, "StationMerger"
        ) as merger_type, mock.patch.object(
            finderexec, "FinDerExecutable"
        ) as executable_type:
            felt_type.return_value.query.return_value = (
                200,
                ProviderEvent(),
                {"felt_intensities": object()},
            )
            felt_type.return_value.get_feltreports.return_value = felt_provider
            merger_type.return_value.merge.return_value = felt_records
            executable_type.return_value.execute.side_effect = RuntimeError(
                "downstream boundary reached"
            )

            with self.assertRaisesRegex(
                RuntimeError, "downstream boundary reached"
            ):
                manager.process_event(EVENT_ID)

        self.assertEqual(
            manager.available_results,
            {EMSC_FELT_REPORT_SERVICE: felt_records},
        )
        self.assertIs(
            manager.available_results[EMSC_FELT_REPORT_SERVICE],
            felt_records,
        )
        outcome = manager.metadata["provider_outcomes"][
            EMSC_FELT_REPORT_SERVICE
        ]
        self.assertEqual(outcome["normalized_count"], 1)
        self.assertIsNone(outcome["failure_kind"])
        mapping, priority = handoff.call_args.args
        self.assertIs(mapping, manager.available_results)
        merger_type.assert_called_once_with(
            service_priority=priority,
            logger=manager.logger,
        )
        merger_type.return_value.merge.assert_called_once_with(mapping)
        executable_type.return_value.execute.assert_called_once_with(
            event_data=manager.event_context,
            amplitudes=felt_records,
            augmented_event_id="provider-event_t00000",
        )

    def test_instrumental_and_felt_mapping_reaches_handoff_unchanged(self):
        manager = self.manager(enabled=[
            ESM_SHAKEMAP_SERVICE,
            EMSC_FELT_REPORT_SERVICE,
        ])
        esm_provider = object()
        felt_provider = object()
        esm_records = [{"source": "ESM"}]
        felt_records = [{"source": "EMSC"}]
        merged_records = esm_records + felt_records

        def normalize(service_name, event_context, value):
            if service_name == ESM_SHAKEMAP_SERVICE:
                self.assertIs(value, esm_provider)
                return esm_records
            self.assertIs(value, felt_provider)
            return felt_records

        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "EMSCFeltReportClient"
        ) as felt_type, mock.patch.object(
            manager,
            "_normalize_provider",
            side_effect=normalize,
        ), mock.patch.object(
            findermanager, "StationMerger"
        ) as merger_type, mock.patch.object(
            manager,
            "_merge_available_results",
            wraps=manager._merge_available_results,
        ) as handoff, mock.patch.object(
            finderexec, "FinDerExecutable"
        ) as executable_type:
            esm_type.return_value.query.return_value = (
                200,
                ProviderEvent(),
                {"station_amplitudes": esm_provider},
            )
            felt_type.return_value.query.return_value = (
                200,
                ProviderEvent(),
                {"felt_intensities": object()},
            )
            felt_type.return_value.get_feltreports.return_value = felt_provider
            merger_type.return_value.merge.return_value = merged_records
            executable_type.return_value.execute.side_effect = RuntimeError(
                "downstream boundary reached"
            )

            with self.assertRaisesRegex(
                RuntimeError, "downstream boundary reached"
            ):
                manager.process_event(EVENT_ID)

        mapping, priority = handoff.call_args.args
        self.assertIs(mapping, manager.available_results)
        self.assertEqual(
            list(mapping),
            [ESM_SHAKEMAP_SERVICE, EMSC_FELT_REPORT_SERVICE],
        )
        self.assertIs(mapping[ESM_SHAKEMAP_SERVICE], esm_records)
        self.assertIs(mapping[EMSC_FELT_REPORT_SERVICE], felt_records)
        merger_type.assert_called_once_with(
            service_priority=priority,
            logger=manager.logger,
        )
        merger_type.return_value.merge.assert_called_once_with(mapping)
        executable_type.return_value.execute.assert_called_once_with(
            event_data=manager.event_context,
            amplitudes=merged_records,
            augmented_event_id="provider-event_t00000",
        )
        self.assertEqual(
            set(manager.metadata["provider_outcomes"]),
            {ESM_SHAKEMAP_SERVICE, EMSC_FELT_REPORT_SERVICE},
        )

    def test_non_200_usable_data_normalizes_and_retains_aggregate_status(self):
        manager = self.manager(enabled=[ESM_SHAKEMAP_SERVICE])
        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            manager,
            "_normalize_provider",
            return_value=[{"source": "ESM"}],
        ):
            esm_type.return_value.query.return_value = self.usable_result(
                ESM_SHAKEMAP_SERVICE,
                code=503,
            )
            acquired = manager._acquire_enabled_providers(EVENT_ID)
            context = acquired[ESM_SHAKEMAP_SERVICE]["event_context"]
            available = manager._normalize_acquired_providers(
                acquired, context, EVENT_ID
            )

        outcome = acquired[ESM_SHAKEMAP_SERVICE]["outcome"]
        self.assertEqual(available[ESM_SHAKEMAP_SERVICE], [{"source": "ESM"}])
        self.assertEqual(outcome["status_code"], 503)
        self.assertEqual(outcome["normalized_count"], 1)
        self.assertIsNone(outcome["failure_kind"])
        self.assertTrue(outcome["event_context_usable"])

    def test_malformed_observation_results_preserve_independent_context(self):
        malformed = {
            "non-mapping": (200, ProviderEvent(), None),
            "missing-key": (200, ProviderEvent(), {}),
            "missing-view": (200, ProviderEvent(), {"station_amplitudes": None}),
        }
        for label, query_result in malformed.items():
            with self.subTest(label=label):
                manager = self.manager(enabled=[ESM_SHAKEMAP_SERVICE])
                with mock.patch.object(
                    findermanager, "ESMShakeMapClient"
                ) as esm_type:
                    esm_type.return_value.query.return_value = query_result
                    acquired = manager._acquire_enabled_providers(EVENT_ID)

                provider = acquired[ESM_SHAKEMAP_SERVICE]
                self.assertIsNotNone(provider["event_context"])
                self.assertIsNone(provider["scientific_value"])
                self.assertEqual(
                    provider["outcome"]["failure_kind"],
                    "invalid-result",
                )
                self.assertTrue(
                    provider["outcome"]["event_context_usable"]
                )

    def test_empty_dataset_keeps_context_and_becomes_zero_result(self):
        manager = self.manager(enabled=[ESM_SHAKEMAP_SERVICE])
        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            manager, "_normalize_provider", return_value=[]
        ):
            esm_type.return_value.query.return_value = (
                200,
                ProviderEvent(),
                {"station_amplitudes": []},
            )
            acquired = manager._acquire_enabled_providers(EVENT_ID)
            provider = acquired[ESM_SHAKEMAP_SERVICE]
            available = manager._normalize_acquired_providers(
                acquired,
                provider["event_context"],
                EVENT_ID,
            )

        self.assertIsNotNone(provider["event_context"])
        self.assertIs(provider["scientific_value"],
                      esm_type.return_value.query.return_value[2][
                          "station_amplitudes"
                      ])
        self.assertEqual(available, {ESM_SHAKEMAP_SERVICE: []})
        self.assertIsNone(provider["outcome"]["failure_kind"])
        self.assertEqual(provider["outcome"]["normalized_count"], 0)
        manager.logger.error.assert_called()

    def test_malformed_tuple_and_missing_felt_view_have_visible_outcomes(self):
        cases = (
            (ESM_SHAKEMAP_SERVICE, (200, ProviderEvent())),
            (EMSC_FELT_REPORT_SERVICE,
             (200, ProviderEvent(), {"felt_intensities": object()})),
        )
        for service_name, query_result in cases:
            with self.subTest(service_name=service_name):
                manager = self.manager(enabled=[service_name])
                client_name = (
                    "ESMShakeMapClient"
                    if service_name == ESM_SHAKEMAP_SERVICE
                    else "EMSCFeltReportClient"
                )
                with mock.patch.object(
                    findermanager, client_name
                ) as client_type:
                    client_type.return_value.query.return_value = query_result
                    if service_name == EMSC_FELT_REPORT_SERVICE:
                        client_type.return_value.get_feltreports.return_value = None
                    acquired = manager._acquire_enabled_providers(EVENT_ID)

                outcome = acquired[service_name]["outcome"]
                self.assertEqual(outcome["failure_kind"], "invalid-result")
                self.assertEqual(outcome["normalized_count"], 0)

    def test_dependency_model_failure_does_not_discard_another_provider(self):
        manager = self.manager()
        malformed_esm_model = mock.Mock()
        malformed_esm_model.get_stations.side_effect = AttributeError(
            "malformed ESM station collection"
        )
        acquired = {
            ESM_SHAKEMAP_SERVICE: {
                "scientific_value": malformed_esm_model,
                "outcome": manager._new_provider_outcome(),
            },
            RRSM_PEAK_MOTION_SERVICE: {
                "scientific_value": object(),
                "outcome": manager._new_provider_outcome(),
            },
        }
        context = EventContext.from_provider_model(
            ProviderEvent(), requested_event_id=EVENT_ID
        )
        with mock.patch.object(
            findermanager.RRSMPeakMotionDataFormatter,
            "extract_raw_stations",
            return_value=["rrsm"],
        ):
            available = manager._normalize_acquired_providers(
                acquired, context, EVENT_ID
            )

        self.assertEqual(available[ESM_SHAKEMAP_SERVICE], [])
        self.assertEqual(available[RRSM_PEAK_MOTION_SERVICE], ["rrsm"])
        self.assertEqual(
            acquired[ESM_SHAKEMAP_SERVICE]["outcome"]["failure_kind"],
            "exception",
        )

    def test_project_owned_type_error_from_normalization_propagates(self):
        manager = self.manager(enabled=[ESM_SHAKEMAP_SERVICE])
        context = EventContext.from_provider_model(
            ProviderEvent(), requested_event_id=EVENT_ID
        )
        outcome = manager._new_provider_outcome()
        acquired = {
            ESM_SHAKEMAP_SERVICE: {
                "scientific_value": object(),
                "outcome": outcome,
            }
        }
        defect = TypeError("project-owned defect")

        with mock.patch.object(
            manager,
            "_normalize_provider",
            side_effect=defect,
        ):
            with self.assertRaises(TypeError) as raised:
                manager._normalize_acquired_providers(
                    acquired, context, EVENT_ID
                )

        self.assertIs(raised.exception, defect)
        self.assertIsNone(outcome["failure_kind"])

    def test_provider_event_accessor_failure_is_contained_as_bad_context(self):
        manager = self.manager(enabled=[ESM_SHAKEMAP_SERVICE])
        event_candidate = ProviderEvent()
        event_candidate.get_latitude = mock.Mock(
            side_effect=TypeError("malformed dependency accessor")
        )
        scientific_value = object()
        with mock.patch.object(
            findermanager,
            "ESMShakeMapClient",
        ) as esm_type:
            esm_type.return_value.query.return_value = (
                200,
                event_candidate,
                {"station_amplitudes": scientific_value},
            )
            acquired = manager._acquire_enabled_providers(EVENT_ID)

        provider = acquired[ESM_SHAKEMAP_SERVICE]
        self.assertIsNone(provider["event_context"])
        self.assertIs(provider["scientific_value"], scientific_value)
        self.assertFalse(provider["outcome"]["event_context_usable"])
        self.assertIsNotNone(provider["outcome"]["context_diagnostic"])
        self.assertIsNone(provider["outcome"]["failure_kind"])

    def test_project_owned_event_context_type_error_propagates(self):
        manager = self.manager(enabled=[ESM_SHAKEMAP_SERVICE])
        defect = TypeError("project-owned context defect")
        with mock.patch.object(
            findermanager,
            "ESMShakeMapClient",
        ) as esm_type, mock.patch.object(
            EventContext,
            "_from_values",
            side_effect=defect,
        ):
            esm_type.return_value.query.return_value = (
                200,
                ProviderEvent(),
                {"station_amplitudes": object()},
            )
            with self.assertRaises(TypeError) as raised:
                manager._acquire_enabled_providers(EVENT_ID)

        self.assertIs(raised.exception, defect)

    def test_alert_context_controls_all_normalizers_and_metadata(self):
        alert_context = EventContext.from_provider_model(
            ProviderEvent(latitude=42.0, longitude=13.0),
            requested_event_id=EVENT_ID,
        )
        manager = self.manager(
            entry_kind=findermanager.FinDerManager.ALERT_BACKED,
            event_context=alert_context,
        )
        contradictory = ProviderEvent(latitude=-35.0, longitude=120.0)
        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "RRSMPeakMotionClient"
        ) as rrsm_type, mock.patch.object(
            manager,
            "_normalize_provider",
            side_effect=lambda name, context, value: [context.get_latitude()],
        ) as normalize, mock.patch.object(
            findermanager, "StationMerger"
        ) as merger_type:
            esm_type.return_value.query.return_value = self.usable_result(
                ESM_SHAKEMAP_SERVICE, event=contradictory
            )
            rrsm_type.return_value.query.return_value = self.usable_result(
                RRSM_PEAK_MOTION_SERVICE, event=contradictory
            )
            merger_type.return_value.merge.return_value = []

            self.assertIsNone(manager.process_event(EVENT_ID))

        self.assertEqual(normalize.call_count, 2)
        self.assertTrue(
            all(call.args[1] is alert_context for call in normalize.call_args_list)
        )
        self.assertEqual(manager.metadata["latitude"], 42.0)
        self.assertIs(manager.event_context, alert_context)

    def test_on_demand_uses_priority_context_with_lower_priority_observations(self):
        manager = self.manager(
            enabled=[RRSM_PEAK_MOTION_SERVICE, ESM_SHAKEMAP_SERVICE],
            priority=[ESM_SHAKEMAP_SERVICE, RRSM_PEAK_MOTION_SERVICE],
        )
        manager.finder_configuration_name = None
        manager.finder_configuration = None
        esm_event = ProviderEvent(latitude=47.0, longitude=8.0)
        rrsm_event = ProviderEvent(latitude=40.0, longitude=20.0)
        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "RRSMPeakMotionClient"
        ) as rrsm_type, mock.patch.object(
            manager,
            "_normalize_provider",
            return_value=[{"timestamp-source": "common"}],
        ) as normalize, mock.patch.object(
            manager, "_resolve_finder_configuration_from_context"
        ) as resolve_region, mock.patch.object(
            findermanager, "StationMerger"
        ) as merger_type:
            esm_type.return_value.query.return_value = (
                200, esm_event, {"station_amplitudes": None}
            )
            rrsm_type.return_value.query.return_value = self.usable_result(
                RRSM_PEAK_MOTION_SERVICE, event=rrsm_event
            )
            merger_type.return_value.merge.return_value = []

            self.assertIsNone(manager.process_event(EVENT_ID))

        rrsm_type.return_value.query.assert_called_once_with(event_id=EVENT_ID)
        esm_type.return_value.query.assert_called_once_with(event_id=EVENT_ID)
        self.assertEqual(manager.event_context.get_latitude(), 47.0)
        normalize.assert_called_once()
        self.assertIs(normalize.call_args.args[1], manager.event_context)
        resolve_region.assert_called_once_with(manager.event_context)
        self.assertEqual(
            manager.available_results[RRSM_PEAK_MOTION_SERVICE],
            [{"timestamp-source": "common"}],
        )
        self.assertEqual(
            manager.metadata["provider_outcomes"][ESM_SHAKEMAP_SERVICE][
                "failure_kind"
            ],
            "invalid-result",
        )

    def test_unusable_high_priority_context_falls_through_but_data_survives(self):
        manager = self.manager()
        esm_value = object()
        rrsm_value = object()
        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "RRSMPeakMotionClient"
        ) as rrsm_type, mock.patch.object(
            manager,
            "_normalize_provider",
            side_effect=[["esm"], ["rrsm"]],
        ), mock.patch.object(
            findermanager, "StationMerger"
        ) as merger_type:
            esm_type.return_value.query.return_value = self.usable_result(
                ESM_SHAKEMAP_SERVICE,
                event=ProviderEvent(event_id="wrong-event"),
                value=esm_value,
            )
            rrsm_type.return_value.query.return_value = self.usable_result(
                RRSM_PEAK_MOTION_SERVICE,
                value=rrsm_value,
            )
            merger_type.return_value.merge.return_value = []

            self.assertIsNone(manager.process_event(EVENT_ID))

        self.assertEqual(manager.event_context.get_event_id(), EVENT_ID)
        self.assertEqual(manager.available_results[ESM_SHAKEMAP_SERVICE], ["esm"])
        esm_outcome = manager.metadata["provider_outcomes"][
            ESM_SHAKEMAP_SERVICE
        ]
        self.assertFalse(esm_outcome["event_context_usable"])
        self.assertIsNotNone(esm_outcome["context_diagnostic"])

    def test_no_on_demand_context_stops_before_normalization_and_region(self):
        manager = self.manager()
        manager.finder_configuration_name = None
        manager.finder_configuration = None
        with mock.patch.object(
            findermanager, "ESMShakeMapClient"
        ) as esm_type, mock.patch.object(
            findermanager, "RRSMPeakMotionClient"
        ) as rrsm_type, mock.patch.object(
            manager, "_normalize_provider"
        ) as normalize, mock.patch.object(
            manager, "_resolve_finder_configuration_from_context"
        ) as resolve_region, mock.patch.object(
            findermanager, "StationMerger"
        ) as merger_type:
            esm_type.return_value.query.return_value = (
                200, None, {"station_amplitudes": object()}
            )
            rrsm_type.return_value.query.return_value = (
                200, None, {"peak_motion": object()}
            )

            self.assertIsNone(manager.process_event(EVENT_ID))

        normalize.assert_not_called()
        resolve_region.assert_not_called()
        merger_type.assert_not_called()
        summary = manager.alert_event_context()["service_summary"]
        self.assertEqual(summary[ESM_SHAKEMAP_SERVICE]["status"], "unavailable")
        self.assertIsNone(summary[ESM_SHAKEMAP_SERVICE]["normalized_count"])
        self.assertEqual(
            manager.available_results,
            {ESM_SHAKEMAP_SERVICE: [], RRSM_PEAK_MOTION_SERVICE: []},
        )


if __name__ == "__main__":
    unittest.main()
