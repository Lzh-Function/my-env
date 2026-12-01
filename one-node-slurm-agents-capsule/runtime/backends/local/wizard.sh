# The wizard's backend steps on the local backend: everything runs on this machine, so there is no
# place to choose and no hold job. Sourced by backend.sh; the core wizard calls these by name.

wizard_overlap_available() { return 1; }

wizard_uses_job_resources() { return 1; }

wizard_start_hold() { return 0; }

wizard_hold() {
    wizard_banner '確保ジョブは Slurm のための機能で、ローカル版（このマシンで直接起動）では使いません。'
}
