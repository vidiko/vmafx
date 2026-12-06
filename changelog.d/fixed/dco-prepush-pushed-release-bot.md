- **The DCO pre-push hook no longer refuses a release-bot lock refresh that is
  already on the pull request branch.** Only that refresh shape is exempted,
  and only once the commit is already pushed to the remote branch (ADR-3658).
  Review-bot commits pulled from a branch and unsigned outgoing commits stay
  refused.
