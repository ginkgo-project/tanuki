# Tanuki

Tanuki is the review bot for [Ginkgo](https://github.com/ginkgo-project/ginkgo)
pull requests. A maintainer comments `@gko-tanuki review "<message>"` on a pull
request; Tanuki reviews the change against Ginkgo's own review rules
(`REVIEWING.md` and the `ginkgo-code-review` skill, taken from the pull
request's target branch) and posts one review with inline comments and
suggestions. It never approves, requests changes or merges.

Tanuki runs as a GitHub App (`gko-tanuki`) on a self-hosted VM. Each review
runs in an isolated container that holds the pull request's code and the rules
but no secrets. Setup and operation are described in [docs/setup.md](docs/setup.md).
