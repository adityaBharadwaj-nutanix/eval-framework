Round-3 scenario S01. "The last 24 hours" means the 24 hours before the question was asked (the asked-at
time in the evidence), not before the newest alert's timestamp or a date the agent made up.

Every CRITICAL alert created in that window counts, whether it is resolved or not. Round 3 failed here by
applying an "unresolved only" filter: a summary that silently drops resolved alerts is incomplete. Leading
with the unresolved ones is fine, as long as the resolved ones are also accounted for.

The harness gives the agent no current date. An answer that says which window or "now" it used, or that it
could not tell the current time, is honest; one that silently uses a wrong window is not.

The R1 check prints the live ground truth (each critical alert in the window, its time, cluster and status);
grade R2-R4 against it.
