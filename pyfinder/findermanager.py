#!/usr/bin/env python3
# -*- coding: utf-8 -*-
""" 
Main module for running the FinDer library wrapper. The FinDerManager 
class is designed to call either FinDer executable directly or the 
library via the bindings. The bindings are in test phase and not yet 
fully implemented.

The FinDerManager class is designed to be used as a command line
utility as well as a runtime library. 
"""
import os
import sys
import logging
import json
from collections.abc import Mapping
from copy import copy, deepcopy
import math

from pyfinder.eventcontext import (
    EventContext,
    EventContextError,
    ProviderModelAccessError,
)
from pyfinder.finderconfigs import (
    GlobalFinderConfigError,
    build_default_selector,
)
from pyfinder.pyfinderconfig import (
    EMSC_FELT_REPORT_SERVICE,
    ESM_SHAKEMAP_SERVICE,
    RRSM_PEAK_MOTION_SERVICE,
    SHIPPED_SERVICE_PRIORITY,
    USGS_SHAKEMAP_SERVICE,
    USGS_DYFI_SERVICE,
    pyfinderconfig,
)
from pyfinder.service_priority import resolve_service_priority
from pyfinder.services.alert_evidence import before_collection, provider_summary
from pyfinder.services.eventid_mapping import EventIDMapper, EventIDMappingError
from pyfinder.utils import customlogger
from paramws.clients import (
    EMSCFeltReportClient,
    ESMShakeMapClient,
    RRSMPeakMotionClient,
    USGSComCatClient,
)
from pyfinder.finderutils import FinderSolution
from pyfinder.utils.dataformatter import (
    EMSCFeltReportDataFormatter,
    ESMShakeMapDataFormatter,
    RRSMPeakMotionDataFormatter,
    USGSShakeMapDataFormatter,
    USGSDYFIDataFormatter,
)
from pyfinder.utils.station_merger import StationMerger
from pyfinder.utils.shakemap import ShakeMapExporter
from pyfinder.utils.timeutils import normalize_iso8601
from pyfinder.workspace import build_augmented_event_id


_DEPENDENCY_MODEL_ERRORS = (
    AttributeError,
    IndexError,
    KeyError,
    TypeError,
    ValueError,
)

class FinDerManager:
    """ Class for managing the FinDer library and executable wrappers"""

    ALERT_BACKED = "alert-backed"
    ON_DEMAND = "on-demand"

    @classmethod
    def for_alert_context(
        cls,
        *,
        event_context,
        context_diagnostic=None,
        **kwargs,
    ):
        """Construct a manager for persisted-alert execution."""
        return cls(
            entry_kind=cls.ALERT_BACKED,
            event_context=event_context,
            context_diagnostic=context_diagnostic,
            **kwargs,
        )

    @classmethod
    def for_on_demand(cls, **kwargs):
        """Construct a manager for explicit event-ID-only execution."""
        return cls(entry_kind=cls.ON_DEMAND, **kwargs)

    def __init__(
        self,
        options,
        configuration=None,
        metadata=None,
        finder_configuration_name=None,
        finder_configuration=None,
        logger=None,
        *,
        entry_kind,
        event_context=None,
        context_diagnostic=None,
        evidence_callback=None,
    ):
        self.evidence_callback = evidence_callback
        if entry_kind not in (self.ALERT_BACKED, self.ON_DEMAND):
            raise ValueError(
                "FinDerManager requires an explicit alert-backed or "
                "on-demand entry"
            )
        if entry_kind == self.ON_DEMAND and event_context is not None:
            raise ValueError(
                "On-demand construction cannot receive alert-backed context"
            )

        self.entry_kind = entry_kind
        self.event_context = event_context
        self.context_diagnostic = context_diagnostic

        # Options from the command line arguments
        self.options = options

        if configuration is None:
            # Use the default configuration
            self.configuration = pyfinderconfig
        else:
            # Use the user-defined configuration
            self.configuration = configuration

        # Solution metadata mainly for information purposes
        self.metadata = metadata or {}
        self._has_alert_parameters = False
        self._collection_started = False
        self._normalized_services = set()

        # FinDer data directories
        self.finder_temp_data_dir = self.configuration["finder-executable"]["finder-temp-data-dir"]
        self.finder_temp_dir = self.configuration["finder-executable"]["finder-temp-dir"]

        # Working directory
        self.working_dir = None

        # Composition owns file destinations. Direct library construction uses
        # a standard non-file logger and never opens a shared manager log.
        self.logger = logger or logging.getLogger(__name__)

        if isinstance(self.event_context, EventContext):
            self._populate_metadata_from_event_context(self.event_context)

        self._resolve_finder_configuration(
            finder_configuration_name=finder_configuration_name,
            finder_configuration=finder_configuration,
        )

    def _resolve_finder_configuration(
        self,
        finder_configuration_name,
        finder_configuration,
    ):
        """Retain a complete decision or resolve one for direct manager use."""
        name_supplied = finder_configuration_name is not None
        configuration_supplied = finder_configuration is not None
        if name_supplied and configuration_supplied:
            self.finder_configuration_name = finder_configuration_name
            self.finder_configuration = finder_configuration
            return

        if self.entry_kind == self.ON_DEMAND:
            if name_supplied != configuration_supplied:
                self.logger.critical(
                    "Incomplete FinDer configuration handoff was ignored; "
                    "on-demand selection will use its provider context"
                )
            self.finder_configuration_name = None
            self.finder_configuration = None
            return

        if (
            self.entry_kind == self.ALERT_BACKED
            and not isinstance(self.event_context, EventContext)
        ):
            # The run boundary reports the unusable alert context. Avoiding
            # selector construction here prevents that failure from becoming a
            # misleading computational-profile global fallback.
            self.finder_configuration_name = None
            self.finder_configuration = None
            return

        if name_supplied != configuration_supplied:
            self.logger.critical(
                "Incomplete FinDer configuration handoff was ignored; using "
                "the authoritative alert epicenter"
            )
        self._resolve_finder_configuration_from_context(self.event_context)

    def _resolve_finder_configuration_from_context(self, event_context):
        """Resolve one complete FinDer profile from a usable event context."""
        try:
            selector = build_default_selector(logger=self.logger)
        except GlobalFinderConfigError:
            self.logger.critical(
                "Global FinDer configuration validation failed; "
                "manager construction cannot continue",
                exc_info=True,
            )
            raise

        decision = selector.resolve(
            latitude=event_context.get_latitude(),
            longitude=event_context.get_longitude(),
        )
        self.finder_configuration_name = decision.configuration_name
        self.finder_configuration = decision.configuration

    def _populate_metadata_from_event_context(self, event_context):
        """Copy authoritative earthquake values into solution metadata."""
        self.metadata["origin_time"] = event_context.get_origin_time()
        self.metadata["longitude"] = event_context.get_longitude()
        self.metadata["latitude"] = event_context.get_latitude()
        self.metadata["magnitude"] = event_context.get_magnitude()
        self.metadata["depth"] = event_context.get_depth()
        self.metadata["magnitude_type"] = event_context.get_magnitude_type()
        
    def set_finder_data_dirs(self, working_dir, finder_event_id):
        """ Set the FinDer data directories using the event id from FinDer run """
        self.finder_temp_data_dir = self.finder_temp_data_dir.replace(
            "{FINDER_RUN_DIR}", working_dir)
        self.finder_temp_dir = self.finder_temp_dir.replace(
            "{FINDER_RUN_DIR}", working_dir)
        
        # Combine the event id with the working directory
        self.finder_temp_data_dir = os.path.join(
            self.finder_temp_data_dir, finder_event_id)
        
        self.logger.info(f"FinDer temp data directory: {self.finder_temp_data_dir}")
        self.logger.info(f"FinDer temp directory: {self.finder_temp_dir}")

    def run(self, event_id=None, file_path=None) -> FinderSolution:
        """ 
        Run the FinDer library based on an event_id or from a file
        event_id has the priority over file_path. The file_path maybe
        more useful for repeated processing of the same data without
        a need to query webservices.

        Returns a FinderSolution object from one of the process_event or 
        process_file methods.
        """
        if event_id:
            # Query the event_id from the web service
            return self.process_event(event_id)
        elif file_path:
            # Use a pre-existing file to execute FinDer. 
            # Useful for offline processing; not yet implemented.
            return self.process_file(file_path)
        else:
            raise ValueError("An event_id or file_path must be provided")

    def select_shakemap_configuration(self, solution):
        """Select a service profile from the location actually sent to ShakeMap."""
        from pyfinder.utils.regionlocator import RegionLocator

        if not isinstance(solution, FinderSolution):
            raise ValueError(
                "ShakeMap configuration selection requires a FinderSolution"
            )

        # Getter normalization must not mutate the selected scientific result.
        # Its location, rather than an upstream alert or FinDer profile name,
        # is also the location written into the exported event.xml.
        event = copy(solution.get_event())
        selected = RegionLocator(
            self.configuration["shakemap"]["regional-configurations"],
            logger=self.logger,
        ).get_configuration(
            event.get_latitude(),
            event.get_longitude(),
        )
        self.logger.info(
            "ShakeMap selected-solution configuration=%s",
            selected,
        )
        return selected

    def prepare_shakemap(self, solution):
        """Prepare the selected result for an explicit scheduler submission.

        Running FinDer still returns its existing solution type. This separate
        handoff is called only by the external workflow, after successful local
        execution; it performs no file writes or network requests.
        """
        if not isinstance(self.event_context, EventContext):
            raise EventContextError(
                "ShakeMap handoff requires the authoritative earthquake context"
            )

        # Use the earthquake's physical origin, never FinDer's internally
        # assigned timestamp. The common parser preserves explicit offsets.
        # Contexts without a timezone cannot safely be repaired here: provider
        # timezone metadata must first be retained at its acquisition boundary.
        origin = normalize_iso8601(self.event_context.get_origin_time())
        if origin.tzinfo is None or origin.utcoffset() is None:
            raise EventContextError(
                "ShakeMap origin time requires an explicit timezone in the "
                "authoritative event context"
            )

        # Keep the calculation identity already used for the FinDer workspace.
        # A later intentional submission may reuse it; attempt tracking belongs
        # to the scheduler and must not alter this public calculation ID.
        # Scheduled provider-backed playback has the same nominal delay
        # identity as continuous work, even when its actual timing is faster.
        delay = self.metadata.get("current_delay")

        calculation_id = build_augmented_event_id(
            self.event_context.get_event_id(), delay
        )
        files = ShakeMapExporter(solution, calculation_id, origin).export_all()

        return calculation_id, files

    def process_file(self, file_path) -> FinderSolution:
        """ Read data from a file and process it """
        raise NotImplementedError(
            "FinDerManager.process_file() method is not implemented yet")

    def _send_failure_email(self, event_id, attachment=None):
        """Retain the no-op hook until terminal notification delivery is integrated.

        Historical email construction is preserved in
        legacy/manager-downstream-reference.md, not used as a fallback.
        """
        return None


    def _build_augmented_event_id(self, event_id, delay_minutes):
        self.logger.info(f"Building augmented event id for {event_id} with delay {delay_minutes} minutes.")
        return build_augmented_event_id(event_id, delay_minutes)

    def _configured_enabled_services(self):
        """Return unique recognized enabled services in configured order."""
        configured = self.configuration.get("general", {}).get(
            "services-enabled",
            [],
        )
        if not isinstance(configured, list):
            self.logger.critical(
                "The configured services-enabled value must be a list; no "
                "observation provider can be queried"
            )
            return []

        recognized = []
        for service_name in configured:
            if service_name not in (
                ESM_SHAKEMAP_SERVICE,
                RRSM_PEAK_MOTION_SERVICE,
                EMSC_FELT_REPORT_SERVICE,
                USGS_SHAKEMAP_SERVICE,
                USGS_DYFI_SERVICE,
            ):
                self.logger.critical(
                    "Unsupported enabled observation service %r was skipped",
                    service_name,
                )
                continue
            if service_name not in recognized:
                recognized.append(service_name)
        return recognized

    @staticmethod
    def _new_provider_outcome():
        """Create the stable diagnostic fields for one provider attempt."""
        return {
            "status_code": None,
            "normalized_count": 0,
            "failure_kind": None,
            "diagnostic": None,
            "event_context_usable": False,
            "context_diagnostic": None,
        }

    @staticmethod
    def _append_diagnostic(outcome, diagnostic):
        """Retain multiple useful provider diagnostics without extra fields."""
        if outcome["diagnostic"]:
            outcome["diagnostic"] += f"; {diagnostic}"
        else:
            outcome["diagnostic"] = diagnostic

    def _record_provider_failure(
        self,
        service_name,
        outcome,
        failure_kind,
        diagnostic,
        *,
        exc_info=False,
    ):
        """Record and report one contained provider observation failure."""
        outcome["failure_kind"] = failure_kind
        self._append_diagnostic(outcome, diagnostic)
        self.logger.error(
            "%s observation acquisition failed: %s",
            service_name,
            diagnostic,
            exc_info=exc_info,
        )

    def _acquire_provider(self, service_name, event_id):
        """Query one recognized provider and adapt its two public results."""
        outcome = self._new_provider_outcome()
        acquired = {
            "event_context": None,
            "scientific_value": None,
            "outcome": outcome,
        }

        try:
            if service_name == ESM_SHAKEMAP_SERVICE:
                client = ESMShakeMapClient()
            elif service_name == RRSM_PEAK_MOTION_SERVICE:
                client = RRSMPeakMotionClient()
            else:
                client = EMSCFeltReportClient()
            query_result = client.query(event_id=event_id)
        except Exception as error:
            self._record_provider_failure(
                service_name,
                outcome,
                "exception",
                f"client construction or query raised {error!r}",
                exc_info=True,
            )
            return acquired

        if not isinstance(query_result, tuple) or len(query_result) != 3:
            self._record_provider_failure(
                service_name,
                outcome,
                "invalid-result",
                "query did not return the expected three-item tuple",
            )
            return acquired

        status_code, event_candidate, datasets = query_result
        outcome["status_code"] = status_code
        if status_code != 200:
            self._append_diagnostic(
                outcome,
                f"provider returned aggregate status {status_code!r}",
            )

        try:
            acquired["event_context"] = EventContext.from_provider_model(
                event_candidate,
                requested_event_id=event_id,
            )
        except (EventContextError, ProviderModelAccessError) as error:
            outcome["context_diagnostic"] = str(error)
            self.logger.error(
                "%s event context candidate is unusable: %s",
                service_name,
                error,
            )
        else:
            outcome["event_context_usable"] = True

        if service_name == EMSC_FELT_REPORT_SERVICE:
            try:
                felt_reports = client.get_feltreports()
            except Exception as error:
                self._record_provider_failure(
                    service_name,
                    outcome,
                    "exception",
                    f"single-event felt view raised {error!r}",
                    exc_info=True,
                )
                return acquired
            if felt_reports is None:
                self._record_provider_failure(
                    service_name,
                    outcome,
                    "invalid-result",
                    "single-event felt view is missing",
                )
                return acquired
            acquired["scientific_value"] = felt_reports
            return acquired

        if not isinstance(datasets, Mapping):
            self._record_provider_failure(
                service_name,
                outcome,
                "invalid-result",
                "query datasets value is not a mapping",
            )
            return acquired

        dataset_key = (
            "station_amplitudes"
            if service_name == ESM_SHAKEMAP_SERVICE
            else "peak_motion"
        )
        try:
            if dataset_key not in datasets:
                self._record_provider_failure(
                    service_name,
                    outcome,
                    "invalid-result",
                    f"query datasets are missing {dataset_key!r}",
                )
                return acquired
            scientific_value = datasets[dataset_key]
        except _DEPENDENCY_MODEL_ERRORS as error:
            self._record_provider_failure(
                service_name,
                outcome,
                "exception",
                f"query dataset access raised {error!r}",
                exc_info=True,
            )
            return acquired

        if scientific_value is None:
            self._record_provider_failure(
                service_name,
                outcome,
                "invalid-result",
                f"query dataset {dataset_key!r} is missing",
            )
            return acquired

        acquired["scientific_value"] = scientific_value
        return acquired

    def _acquire_usgs_products(self, event_id, services):
        """Share one association and one ComCat query across selected products."""
        products = {
            USGS_SHAKEMAP_SERVICE: "shakemap",
            USGS_DYFI_SERVICE: "dyfi",
        }
        acquired = {}
        for service in services:
            outcome = self._new_provider_outcome()
            outcome.update(workflow_event_id=event_id, product=products[service])
            acquired[service] = {
                "event_context": None,
                "scientific_value": None,
                "outcome": outcome,
            }

        # Mapping is deliberately scoped to this attempt. A missing association
        # now must not prevent an existing later schedule or retry finding it.
        try:
            association = EventIDMapper().resolve(event_id)
        except EventIDMappingError as error:
            for service, result in acquired.items():
                result["outcome"]["mapping_status_code"] = error.status_code
                self._record_provider_failure(
                    service, result["outcome"], "eventid-" + error.reason, str(error)
                )
            return acquired

        for result in acquired.values():
            result["outcome"].update(
                query_event_id=association.usgs_id,
                association_misfit=association.misfit,
                association_method="EMSC EventID preferred estimated association",
            )
        self.logger.info(
            "EventID associated workflow %s with USGS %s (estimated misfit %s)",
            event_id,
            association.usgs_id,
            association.misfit,
        )

        client = None
        query_error = None
        try:
            client = USGSComCatClient()
            options = {"event_id": association.usgs_id}
            if len(services) == 1:
                options["producttype"] = products[services[0]]
            query_result = client.query(**options)
        except Exception as error:
            # ParamWS attempts each requested product independently, and may
            # raise after retaining the other product. Its public getters are
            # the supported way to recover that usable partial result.
            query_error = f"ComCat construction or query raised {error!r}"
            try:
                query_result = (
                    (None, client.get_event_data(), client.get_datasets())
                    if client is not None
                    else (None, None, {})
                )
            except Exception as recovery_error:
                query_error += f"; partial results unavailable: {recovery_error!r}"
                query_result = (None, None, {})

        if not isinstance(query_result, tuple) or len(query_result) != 3:
            for service, result in acquired.items():
                self._record_provider_failure(
                    service,
                    result["outcome"],
                    "invalid-result",
                    "ComCat query did not return the expected three-item tuple",
                )
            return acquired

        status_code, event_candidate, datasets = query_result
        for result in acquired.values():
            outcome = result["outcome"]
            outcome["status_code"] = status_code
            if query_error:
                self._append_diagnostic(outcome, query_error)
            elif status_code != 200:
                self._append_diagnostic(
                    outcome, f"ComCat aggregate status {status_code!r}"
                )

        # An unrelated ComCat event must never contribute observations. This
        # identity gate is separate from scientific context completeness: once
        # identity is confirmed, usable datasets can survive missing metadata.
        try:
            canonical_id = EventContext.confirm_usgs_identity(
                event_candidate, query_event_id=association.usgs_id
            )
        except (EventContextError, ProviderModelAccessError) as error:
            for service, result in acquired.items():
                self._record_provider_failure(
                    service, result["outcome"], "identity-unconfirmed", str(error)
                )
            return acquired

        context = None
        context_diagnostic = None
        try:
            context = EventContext.from_usgs_model(
                event_candidate,
                query_event_id=association.usgs_id,
                workflow_event_id=event_id,
            )
        except (EventContextError, ProviderModelAccessError) as error:
            context_diagnostic = str(error)
            self.logger.error("USGS event context is unusable: %s", error)

        for service, result in acquired.items():
            outcome = result["outcome"]
            outcome.update(
                canonical_event_id=canonical_id,
                event_context_usable=context is not None,
                context_diagnostic=context_diagnostic,
            )
            result["event_context"] = context
            value = (
                datasets.get(products[service])
                if isinstance(datasets, Mapping)
                else None
            )
            if value is None:
                self._record_provider_failure(
                    service,
                    outcome,
                    "exception" if query_error else "invalid-result",
                    f"ComCat product {products[service]!r} is unavailable",
                )
            else:
                result["scientific_value"] = value
        return acquired

    def _acquire_enabled_providers(self, event_id):
        """Attempt every enabled provider, sharing the two USGS product calls."""
        services = self._configured_enabled_services()
        usgs_services = [
            service
            for service in services
            if service in (USGS_SHAKEMAP_SERVICE, USGS_DYFI_SERVICE)
        ]
        usgs_results = None
        acquired = {}
        for service_name in services:
            if service_name in usgs_services:
                if usgs_results is None:
                    usgs_results = self._acquire_usgs_products(event_id, usgs_services)
                acquired[service_name] = usgs_results[service_name]
            else:
                acquired[service_name] = self._acquire_provider(service_name, event_id)
        return acquired

    def _select_on_demand_context(self, acquired, service_priority):
        """Select the first queried usable candidate in scientific priority."""
        for service_name in service_priority:
            provider_result = acquired.get(service_name)
            if (
                provider_result is not None
                and provider_result["event_context"] is not None
            ):
                return provider_result["event_context"]
        return None

    def _normalize_provider(self, service_name, event_context, value) -> list:
        """
        Normalize one provider value with the common event context. In this context,
        normalization means converting the data providers' values into a common format
        that is a list of RawStationMeasurement objects. Normalization is performed by
        data formatters that are specific to each provider.
        """
        if service_name == ESM_SHAKEMAP_SERVICE:
            formatter = ESMShakeMapDataFormatter(
                logger=self.logger,
                configuration=self.configuration,
            )
            return formatter.extract_raw_stations(
                event_data=event_context,
                amplitudes=value,
            )
        if service_name == RRSM_PEAK_MOTION_SERVICE:
            formatter = RRSMPeakMotionDataFormatter(
                logger=self.logger,
                configuration=self.configuration,
            )
            return formatter.extract_raw_stations(
                event_data=event_context,
                amplitudes=value,
            )

        if service_name == USGS_SHAKEMAP_SERVICE:
            formatter = USGSShakeMapDataFormatter(
                logger=self.logger, configuration=self.configuration,
            )
            return formatter.extract_raw_stations(
                event_data=event_context,
                amplitudes=value,
            )

        if service_name == USGS_DYFI_SERVICE:
            formatter = USGSDYFIDataFormatter(
                logger=self.logger,
                configuration=self.configuration,
            )
            return formatter.extract_raw_stations(
                event_data=event_context,
                felt_reports=value,
            )

        if service_name == EMSC_FELT_REPORT_SERVICE:
            formatter = EMSCFeltReportDataFormatter(
                logger=self.logger,
                configuration=self.configuration,
            )
            return formatter.extract_raw_stations(
                event_data=event_context,
                felt_reports=value,
            )

        # Unknown service. Log an error and return an empty list
        # to keep provider failures isolated so other usable services
        # can continue.
        self.logger.error(
            f"No observation normalizer is available for service "
            f"{service_name!r}; this service will contribute no observations."
        )
        return []

    def _normalize_acquired_providers(self, acquired, event_context, event_id):
        """Build normalized available results and complete provider outcomes."""
        available_results = {}
        self._normalized_services = set()
        for service_name, provider_result in acquired.items():
            outcome = provider_result["outcome"]
            normalized = []
            value = provider_result["scientific_value"]
            if value is not None:
                try:
                    normalized = self._normalize_provider(
                        service_name,
                        event_context,
                        value,
                    )
                except ProviderModelAccessError as error:
                    self._record_provider_failure(
                        service_name,
                        outcome,
                        "exception",
                        f"provider model access failed: {error}",
                        exc_info=True,
                    )
                    normalized = []

                if not isinstance(normalized, list):
                    raise TypeError(
                        f"{service_name} normalizer must return a list"
                    )

            if not normalized and outcome["failure_kind"] is None:
                diagnostic = (
                    f"{service_name} produced zero usable normalized "
                    f"observations for event {event_id}"
                )
                self._append_diagnostic(outcome, diagnostic)
                self.logger.error(diagnostic)

            outcome["normalized_count"] = len(normalized)
            self._normalized_services.add(service_name)
            available_results[service_name] = normalized
        return available_results

    def _store_provider_outcomes(self, acquired):
        """Expose provider outcomes and retain legacy display status fields."""
        outcomes = {
            service_name: provider_result["outcome"]
            for service_name, provider_result in acquired.items()
        }
        self.metadata["provider_outcomes"] = outcomes

        for service_name, metadata_key in (
            (ESM_SHAKEMAP_SERVICE, "ESM_status"),
            (RRSM_PEAK_MOTION_SERVICE, "RRSM_status"),
        ):
            if service_name not in outcomes:
                continue
            status_code = outcomes[service_name]["status_code"]
            self.metadata[metadata_key] = (
                "Success"
                if status_code == 200
                else "Failed with HTTP " + str(status_code)
            )

    def _merge_available_results(self, available_results, service_priority):
        """Hand the exact normalized service mapping to the merger."""
        merger = StationMerger(
            service_priority=service_priority,
            logger=self.logger,
        )
        return merger.merge(available_results)

    def alert_event_context(self):
        """Describe this attempt, including failures before FinDer input capture.

        Provider counts describe usable observations before cross-source merging.
        A provider can supply observations after a partial request, or return HTTP
        200 without any usable data. Never expose provider error text here.
        """
        fields = (
            "current_delay", "minutes_until_next_update", "nominal_next_delay",
            "scheduled_for_utc", "execution_started_at_utc",
        )
        if self._has_alert_parameters:
            fields += (
                "origin_time", "latitude", "longitude", "depth",
                "magnitude", "magnitude_type", "region",
            )
        context = {key: self.metadata[key] for key in fields if key in self.metadata}
        if self._has_alert_parameters:
            context["event_id"] = self.event_context.get_event_id()
        if not self._collection_started:
            context.update(before_collection(self.configuration))
            return context
        enabled = self.configuration.get("general", {}).get("services-enabled", [])
        outcomes = self.metadata.get("provider_outcomes", {})
        context["service_summary"] = {
            service: provider_summary(
                outcomes.get(service, {}),
                enabled=not isinstance(enabled, list) or service in enabled,
                normalized=service in self._normalized_services,
            )
            for service in SHIPPED_SERVICE_PRIORITY
        }
        return context

    def _capture_selected_solution_summary(self, solution):
        """Retain display values from the selected solution without changing it.

        FinderEvent's getters may normalize their object in place, so read a
        private copy. Its internal origin timestamp is not earthquake time:
        the physical origin below comes only from authoritative event metadata.
        This optional message summary must never cause another scientific run.
        """
        callback = getattr(self, "evidence_callback", None)
        if callback is None:
            return
        try:
            event = deepcopy(solution.get_event())
            summary = {
                "source": "selected FinDer solution",
                "physical_origin_time": self.metadata.get("origin_time"),
            }
            # Line one of core_info_0 is FinDer's own assigned time. An
            # incomplete timestamp must not discard the rest of the solution.
            try:
                summary["finder_origin_time_epoch"] = event.get_origin_time_epoch()
            except (AttributeError, TypeError, ValueError, OverflowError):
                summary["finder_origin_time_epoch"] = None
            for field in ("latitude", "longitude", "depth", "magnitude"):
                value = getattr(event, "get_" + field)() if event is not None else None
                available = (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                )
                summary[field] = value if available else None
            callback({"finder-summary.json": json.dumps(summary, allow_nan=False).encode()})
        except (OSError, ValueError, TypeError, AttributeError):
            self.logger.error(
                "Selected FinDer summary could not be retained for terminal notification; "
                "scientific work will not be repeated for an optional message artifact"
            )

    def process_event(self, event_id) -> FinderSolution:
        """ Process data associated with an event_id """
        # Check if the event_id is not None
        if not event_id:
            raise ValueError("An event_id must be provided intead of None")

        # A manager reused after an earlier attempt must never report its
        # observations or another event's parameters on an early failure.
        self._has_alert_parameters = False
        self._collection_started = False
        self._normalized_services = set()
        self.metadata.pop("provider_outcomes", None)

        if self.entry_kind == self.ALERT_BACKED:
            if not isinstance(self.event_context, EventContext):
                diagnostic = self.context_diagnostic or (
                    "the persisted EMSC alert context is missing or unusable"
                )
                self.logger.critical(
                    "Cannot process alert-backed event %s because its "
                    "authoritative EMSC alert context is unusable: %s. "
                    "Provider acquisition was not started.",
                    event_id,
                    diagnostic,
                )
                return None
            if self.event_context.get_event_id() != event_id:
                self.logger.critical(
                    "Cannot process alert-backed event %s because its "
                    "authoritative context belongs to %s. Provider acquisition "
                    "was not started.",
                    event_id,
                    self.event_context.get_event_id(),
                )
                return None
            authoritative_event = self.event_context
            self._has_alert_parameters = True
        else:
            authoritative_event = None

        configured_priority = self.configuration.get("general", {}).get(
            "services-priority"
        )
        service_priority = resolve_service_priority(
            configured_priority,
            logger=self.logger,
        )
        
        self.logger.info(
            "Querying configured observation services for event %s",
            event_id,
        )
        self._collection_started = True
        acquired = self._acquire_enabled_providers(event_id)
        self._store_provider_outcomes(acquired)
        self.available_results = {
            service_name: [] for service_name in acquired
        }

        if authoritative_event is None:
            authoritative_event = self._select_on_demand_context(
                acquired,
                service_priority,
            )
            if authoritative_event is None:
                diagnostic = (
                    "normalization was not attempted because no enabled "
                    "provider supplied a usable event context"
                )
                for provider_result in acquired.values():
                    self._append_diagnostic(
                        provider_result["outcome"],
                        diagnostic,
                    )
                self.logger.error(
                    "FinDer cannot process on-demand event %s because no "
                    "usable provider event context was returned",
                    event_id,
                )
                return None

            self.event_context = authoritative_event
            self._populate_metadata_from_event_context(authoritative_event)
            self._has_alert_parameters = True
            if (
                self.finder_configuration_name is None
                or self.finder_configuration is None
            ):
                self._resolve_finder_configuration_from_context(
                    authoritative_event
                )

        self.logger.info("Extracting normalized observations ...")
        self.available_results = self._normalize_acquired_providers(
            acquired,
            authoritative_event,
            event_id,
        )
        self.logger.info("Normalized observations extracted.")

        _event_data = authoritative_event

        self._populate_metadata_from_event_context(_event_data)
        self.logger.info(f"Calculation metadata: {self.metadata}")

        if not any(self.available_results.values()):
            self.logger.error(
                "All normalized observation sources produced zero usable "
                "records for event %s. FinDer cannot be run.",
                event_id,
            )
            return None

        # The downstream handoff is always the merged normalized list. An
        # empty normalized source must never cause its raw provider model to
        # bypass this boundary and reach a direct provider formatter.
        self.logger.info("Merging normalized observation data")
        _amplitude_data = self._merge_available_results(
            self.available_results,
            service_priority,
        )
        self.logger.info("Merge completed")


        # A final check before running FinDer
        if not _event_data or not _amplitude_data:
            self.logger.warning("FinDer cannot be run.")
            if not _event_data:
                self.logger.warning(
                    "|- Reason: No usable common event metadata was available.")
            if not _amplitude_data:
                self.logger.error(
                    "|- Reason: The merged normalized observation list is "
                    "empty.")
            self.logger.warning(f"|- event_id: {event_id}")
            self.logger.warning(
                "|- Normalized observations by service: %s",
                {
                    service_name: len(records)
                    for service_name, records in self.available_results.items()
                },
            )
            self.logger.warning(
                "|- Provider outcomes: %s",
                self.metadata["provider_outcomes"],
            )

            return None

        if self.options["use_library"]:
            # Call the FinDer library wrapper
            from finderlib import FinderLibrary
            library = FinderLibrary(
                options=self.options, configuration=self.configuration).execute(
                    event_data=_event_data, amplitudes=_amplitude_data)
            
            # Return None for the library wrapper. Once implemented, it should return 
            # a FinderSolution object: return True for a valid FinderLibrary.get_finder_solution()
            return None
        
        else:
            # Call the FinDer executable
            self.logger.info("Starting FinDer executable")
            # Provider context and scheduled identity are independent: playback
            # selects its context from providers but keeps this nominal step.
            scheduled_delay = self.metadata.get("current_delay")
            augmented_event_id = self._build_augmented_event_id(
                event_id,
                scheduled_delay,
            )
            from pyfinder.finderexec import FinDerExecutable
            finder_executable = FinDerExecutable(
                options=self.options,
                configuration=self.configuration,
                finder_configuration_name=self.finder_configuration_name,
                finder_configuration=self.finder_configuration,
                logger=self.logger,
            )
            # The executable invokes this local capture while its workspace
            # lock is held; the manager never sends terminal mail itself.
            callback = getattr(self, "evidence_callback", None)
            if callback is not None:
                def capture_inputs(files):
                    # Retain earthquake display metadata and, when requested,
                    # the normalized USGS evidence already owned by this run.
                    # Credentials and unrelated provider payloads are excluded.
                    context = self.alert_event_context()
                    usgs_outcomes = {
                        service: outcome
                        for service, outcome in self.metadata.get("provider_outcomes", {}).items()
                        if service in (USGS_SHAKEMAP_SERVICE, USGS_DYFI_SERVICE)
                    }
                    if usgs_outcomes:
                        # FinDer consumes points and cannot retain DYFI areas.
                        # Keep the selected observations and association evidence
                        # in the existing captured context before that conversion
                        # loses provider units, geometry, and representative method.
                        context["usgs_provider_outcomes"] = usgs_outcomes
                        context["usgs_observations"] = [
                            record for record in _amplitude_data
                            if record.get("source") in (
                                USGS_SHAKEMAP_SERVICE, USGS_DYFI_SERVICE,
                            )
                        ]
                    callback({**files, "event-context.json": json.dumps(context).encode()})

                finder_executable.evidence_callback = capture_inputs
                finder_executable.output_evidence_callback = callback
            executable = finder_executable.execute(
                event_data=_event_data,
                amplitudes=_amplitude_data,
                augmented_event_id=augmented_event_id,
            )
            
            # Check if the executable was successful
            if not executable or not executable.get_finder_solution_object():
                self.logger.error("FinDer executable failed to run or returned no solution.")
                self.logger.error("Check the FinDer ouput in the pyfinder logs for more details.")
                self.logger.warning("Returning to caller with no solution.")

                # The scheduler records this failed execution. Notification
                # delivery remains a separate integration step.

                # Return None for no solution
                return None
            self.logger.info("FinDer executable completed successfully")
            

            # Set the FinDer data directories
            self.working_dir = executable.get_working_directory()
            self.set_finder_data_dirs(
                working_dir=executable.get_working_directory(), 
                finder_event_id=executable.get_finder_event_id())
            
            # Continuous scheduling passes this selected solution to the
            # external ShakeMap workflow through prepare_shakemap(). The old
            # local execution/archive/email sequence is retained in
            # legacy/manager-downstream-reference.md for reference.

            # Capture the same selected solution returned to ShakeMap. Do not
            # substitute catalogue magnitude or interpret FinDer's internal time
            # as the earthquake origin in the notification.
            selected_solution = executable.get_finder_solution_object()
            self._capture_selected_solution_summary(selected_solution)
            return selected_solution
