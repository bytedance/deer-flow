# Regression matrix

[All guides](../../README.md) · [简体中文](../cn/regression.md)

From `backend/` after [setup](quick-start.md), select a behavior below. Each function links to its owning test file. To run one case, combine the filename with the full function name.

```sh
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_grade.py::test_only_the_trials_own_runs_can_supply_evidence
```

The real Gateway cases replace the model response. Read completed trials from Run, verdicts from Grade and eligible and cost pairs from Report. Scripted token counts are estimates.

## Planning, identity and pairing

| Behavior | Test function and file | Expected result or exclusion |
| --- | --- | --- |
| Frozen v2 plan | [`test_frozen_v2_plan_and_seal_are_read_without_rewriting`](../../../../../tests/test_bench_agent_tasks.py) | Reading preserves the old plan and seal byte for byte |
| Moved or edited evidence | [`test_a_seal_does_not_hold_for_evidence_that_was_changed_or_moved`](../../../../../tests/test_bench_agent_tasks.py) | The old seal must fail |
| Runner-owned settings | [`test_plan_refuses_patches_that_reach_runner_owned_settings`](../../../../../tests/test_bench_agent_tasks_run.py) | Refuse overrides before any worker starts |
| Identical assembly | [`test_plan_cli_refuses_a_lever_the_descriptor_does_not_show`](../../../../../tests/test_bench_agent_tasks_run.py) | Reject a configuration lever with no descriptor change |
| Aliased values | [`test_plan_refuses_arms_that_name_one_value_twice`](../../../../../tests/test_bench_agent_tasks_run.py) | Two names resolving to the same value cannot form a contrast |
| Preview mismatch | [`test_an_agent_that_differs_from_the_plan_makes_the_trial_a_harness_error`](../../../../../tests/test_bench_agent_tasks_run.py) | A trial using a different agent records a Harness error |
| Gateway execution | [`test_scripted_experiment_runs_both_arms_through_the_gateway_and_writes_the_contract`](../../../../../tests/test_bench_agent_tasks_run.py) | Both scripted arms write the expected trial contract |
| Grade and plan mismatch | [`test_g3_plan_controls_report_unexpected_duplicates_digest_mismatch_not_graded_and_uneven_exclusions`](../../../../../tests/test_bench_agent_tasks_grade.py) | Reject duplicate or incompatible grades and expose uneven exclusions |
| Missing tasks | [`test_report_plans_missing_tasks_and_pairs_from_experiment_json`](../../../../../tests/test_bench_agent_tasks_grade.py) | The plan keeps missing tasks and repetitions visible |
| Missing usage | [`test_missing_metrics_exclude_both_arms_from_every_cost_mean`](../../../../../tests/test_bench_agent_tasks_grade.py) | Exclude both sides of the pair from every cost mean |

## Errors, observations and usage

| Behavior | Test function and file | Expected result or exclusion |
| --- | --- | --- |
| Timeout during a retry | [`test_a_wall_budget_that_ends_during_a_retry_is_the_providers_failure_on_a_real_gateway`](../../../../../tests/test_bench_agent_tasks_run.py) | A pending retry after a 507 or empty response is blocked at the wall limit |
| Recovery | [`test_a_two_turn_trial_recovers_from_a_provider_failure_on_a_real_gateway`](../../../../../tests/test_bench_agent_tasks_run.py) | After a successful retry grade the resulting attempt normally |
| Receipt ownership | [`test_only_the_trials_own_runs_can_supply_evidence`](../../../../../tests/test_bench_agent_tasks_grade.py) | Reject foreign or duplicate runs, duplicate or conflicting receipts, invalid paths and nonterminal status. One empty delivery is scorable |
| Execution and assembly | [`test_sealed_record_must_match_planned_execution_and_assembly`](../../../../../tests/test_bench_agent_tasks_grade.py) | Completed and wall-limited trials must match their own preview |
| Caller counters | [`test_collector_numbers_logical_calls_and_attempts_and_reads_back_offline`](../../../../../tests/test_bench_agent_tasks_grade.py) | Declared lead and subagent logical calls and attempts are counted separately and survive offline reads |
| Scope and placement | [`test_collector_refuses_records_outside_the_plan`](../../../../../tests/test_bench_agent_tasks_grade.py) | Reject subagent data in a lead-only plan or a logical observation in place of a physical one |
| Manifest verification | [`test_manifest_verification_ties_records_to_the_trial_the_plan_and_the_observer`](../../../../../tests/test_bench_agent_tasks_grade.py) | Bind records to trial, plan and observer even when evidence is resealed |
| Unconfirmed compaction | [`test_unconfirmed_compaction_excludes_only_its_own_pair`](../../../../../tests/test_bench_agent_tasks_grade.py) | Missing messages, wrong shapes, event types or callers exclude only the affected pair |
| Custom template | [`test_scripted_summary_is_opt_in_and_independent_of_lead_retries`](../../../../../tests/test_bench_agent_tasks_run.py) | History and user quotes cannot inflate prefix counts. Unknown boundaries lack a count |
| Template direction | [`test_compaction_observer_mounts_once_per_served_app_and_confirms_the_journal`](../../../../../tests/test_bench_agent_tasks_run.py) | On the Gateway, built-in counts 1 and a direct short template 0. The negative control has no summary call |
| Usage accounting | [`test_metrics_extracts_tokens_cache_tool_errors_callers_and_handles_missing_keys`](../../../../../tests/test_bench_agent_tasks_grade.py) | Reconcile journal and subagent counters without double-counting |
| Cache coverage | [`test_cache_coverage_distinguishes_omitted_partial_and_explicit_zero`](../../../../../tests/test_bench_agent_tasks_grade.py) | Missing or partial is unknown. Explicit zero is measured |

## Scenarios, versions and CI

| Behavior | Test function and file | Expected result or exclusion |
| --- | --- | --- |
| Local source | [`test_public_source_comparisons_resolve_the_checkout_and_apply_the_control_patch`](../../../../../tests/test_bench_agent_tasks_run.py) | Export the checkout and verify that the reviewed patch produces a different tree |
| Trigger and content | [`test_source_tasks_bind_the_request_and_exclude_missed_scenarios`](../../../../../tests/test_bench_agent_tasks_grade.py) | Wrong message or tool IDs fail. A missed boundary excludes the pair. Zero pairs give a null delta |
| Directory inputs | [`test_directory_plan_has_local_tasks_and_scripts_without_host_paths`](../../../../../tests/test_bench_agent_tasks_run.py) | Stage local files even when an installed ID matches |
| Self-contained results | [`test_directory_pipeline_regrades_after_sources_move`](../../../../../tests/test_bench_agent_tasks_run.py) | Regrade the same execution after moving local inputs |
| Directory drift | [`test_directory_freeze_checks_local_drift_before_execution`](../../../../../tests/test_bench_agent_tasks_run.py) | Reject changed definitions, scripts and graders before execution |
| Evidence patches | [`test_evidence_patch_changes_one_example_only_and_never_enters_a_trial`](../../../../../tests/test_bench_agent_tasks.py) | Isolate every variant, reject ambiguous or invalid patches and keep them out of trials |
| Published fields | [`test_report_selects_only_named_numeric_facts_and_marks_excluded_peers`](../../../../../tests/test_bench_agent_tasks_grade.py) | Expose only selected numeric or boolean facts and unknowns. Mark excluded peers |
| Version links | [`test_archive_consumes_one_plan_and_appends_two_grades_and_reports`](../../../../../tests/test_bench_agent_tasks_run.py) | Use the design ID for trial links. Each report points to its own grade |
| CI version checks | [`test_ci_accepts_only_its_complete_clean_pipeline_and_bound_report`](../../../../../tests/test_bench_agent_tasks_run.py) | Reject wrong commits, stages, executions, grades, digests and invalid IDs |
| CI rejection | [`test_ci_rejects_a_completed_grade_without_a_valid_pair`](../../../../../tests/test_bench_agent_tasks_run.py) | A damaged seal can leave a completed pipeline. Insufficient coverage must fail CI |
| Trigger and control | [`test_ci_requires_the_observed_template_contrast_and_confirmed_zero`](../../../../../tests/test_bench_agent_tasks_run.py) | Reject missing observations, incorrect marker counts and unconfirmed zeros |
| Turn materials | [`test_turn_materials_and_persistent_edits`](../../../../../tests/test_bench_agent_tasks_run.py) | Check visibility, rereads and final delivery separately over two and six turns |

## Materials, isolation and documentation

| Behavior | Test function and file | Expected result or exclusion |
| --- | --- | --- |
| Skill activation | [`test_skill_content_frozen_activation_and_offline_grading`](../../../../../tests/test_bench_agent_tasks_run.py) | Match the staged Skill, activation and offline grade |
| Image drift | [`test_replay_rejects_changed_image_before_running_probe`](../../../../../tests/test_bench_agent_tasks_run.py) | Refuse a different image before starting a probe |
| Opt-in Docker | [`test_delivery_in_isolated_docker`](../../../../../tests/test_bench_agent_tasks_run.py) | With local images, check cross-call persistence, per-trial isolation and cleanup |
| CLI examples | [`test_help_names_each_json_document_and_every_example_parses`](../../../../../tests/test_bench_agent_tasks.py) | Parse published command options with the real parser |
| Guide structure | [`test_agent_task_guides_are_paired_and_reachable`](../../../../../tests/test_bench_agent_tasks.py) | Both languages have matching topics and examples. Local links resolve |

Use [the environment guide](environments.md) for the Docker opt-in. Run the [release checks](acceptance.md) for the full suites. Exercise [the quick start](quick-start.md), [context switch](experiments.md), [CI reader](ci.md) and [source examples](middleware.md) in a clean shallow checkout. Test the [Skill](skills.md) examples in a checkout with both commits. Check the report links and failed check IDs as well as totals.

## Read an observation identity

The following excerpt omits `record_version`, `evidence`, `provider`, `seq` and `facts`. See [the complete reference](../../tasks/system-stable-tool-result/reference/evidence.json). Turn, repetition, logical call and attempt are one-based. A retry shares its logical call number. Caller scope can include lead or subagent. An actual subagent record carries its name. Compaction uses a separate `event` identity. The journal middleware name cannot stand in for the observer's caller.

```json
{
  "trial": {"execution_id": "00000000000000000000000000000000", "task_id": "system-stable-tool-result", "arm": "fixture", "rep": 1},
  "call": {"run_id": "run-1", "turn": 1, "caller": "lead", "logical_call": 1, "attempt": 1, "placement": "model_physical"}
}
```

---

[Release checks](acceptance.md) · [Evidence and observers](evidence.md) · [Troubleshooting and privacy](operations.md)
