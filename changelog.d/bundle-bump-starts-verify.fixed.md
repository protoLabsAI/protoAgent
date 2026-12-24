- **Bundle repos now check their own plugin updates.**
  The template's weekly job opened a pull request whose checks GitHub never started, so
  updates waited for someone to click approve and new agents kept getting old plugins. The job
  now starts the checks itself. Bundle repos pick this up by copying the template's
  `verify-bundle.yml` and `bump_pins_pr.sh`.
