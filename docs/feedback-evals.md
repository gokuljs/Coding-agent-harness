# Evaluate feedback

Use the same cases, model and number of trials on each revision. Run the first command on the starting revision and the second on the ending revision. Choose new output paths each time. Saved reports contain aggregate metrics and case names. They exclude model messages, files and tool output.

~~~sh
uv run --locked coding-agent-eval --suite feedback --trials 3 --report /tmp/cipher-before.json
uv run --locked coding-agent-eval --suite feedback --trials 3 --report /tmp/cipher-after.json --compare /tmp/cipher-before.json
~~~

The default feedback suite runs 15 scenarios without a model connection. It uses temporary workspaces, a loopback HTTP server, a PTY, and a local copy of the guest runner. The guest scenario tests workspace separation. Verify deployed image capabilities and Chromium separately.

For a configured live model, add `--live` to both commands. This runs five coding cases with a limit of eight model calls per case per trial. Each model sees a synthetic prompt and can read or edit only the fixture's app.py. No model-supplied command or code runs. Restrict a run to one case, for example with `--case broken-test`. Live calls can incur provider charges.

## Reading the metrics

Overall accuracy counts scenarios that met all expectations. A correct refusal to claim success for a failed check counts as a successful scenario. Case errors count toward the total run count and reduce accuracy.

Coding cases also report the number of unsupported successes shown to users, unresolved new findings, manual steering events, unauthorized tool launches and consecutive attempts that produced the same failure. Verification coverage counts coding runs with an actual pass or failure. A denied or unavailable check provides no coverage.

Repair rate divides successful recoveries by attempted repair cycles. Feedback token counts use Cipher's offline estimator. Mean latency measures complete cases in milliseconds, including local setup. Changes compare the current value with the saved value. Rates appear only where their denominator is positive.
