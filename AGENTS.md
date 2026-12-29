# Maintaining OPPO Health Sync

Agents working for the owner should commit and push completed public changes to yunyunhuaihuai/OPPO-Health-Sync in the same task unless the owner requests local-only work. External contributors should use pull requests.

1. Check the branch, working tree, origin and remote changes. Preserve unrelated work. Never force-push.
2. Keep README.md in Chinese and README.en.md in English. Update both READMEs, the operating guide, examples and attribution when relevant. Keep personal records, private addresses, credentials, logs, signing files and build artifacts out of Git. Use synthetic tests.
3. Run relevant checks, including both README test scripts for server changes. Review the staged diff for private data and run git diff --cached --check.
4. Stage only the intended files. Commit with a descriptive message and push to the verified owner repository on the intended branch (normally main). Respect branch protection. If the remote diverges or authentication fails, preserve the work and report the blocker.
5. Verify the remote commit and report its link, checks, skipped tests and any unpublished changes.
