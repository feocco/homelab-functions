# README prototypes for homelab-functions

Three candidate rewrites of the root `README.md`, for review. Nothing here replaces the
current README. Each option is a human README plus the agent file it implies. Open the
rendered files on GitHub.

| Option | Human file | Agent file | Idea |
| --- | --- | --- | --- |
| A, product page | [a/README.md](a/README.md) | [a/AGENTS.md](a/AGENTS.md) | What it does for the household, as a capability table. |
| B, mental model | [b/README.md](b/README.md) | [b/AGENTS.md](b/AGENTS.md) | Three ideas plus two diagrams. AGENTS.md maps each idea to code. |
| C, pointer | [c/README.md](c/README.md) | [c/AGENTS.md](c/AGENTS.md), [c/llms.txt](c/llms.txt) | Ten lines that defer to the generated docs page. One technical file for agents. |

What changed from today's README in all three: no install, run, environment, data, deploy or
auth detail for humans. That moves to AGENTS.md. The `/v1` route ban stays.

## Maintenance

The current docs page stays fresh because it is rendered from code: `ACCESS_VECTOR` and
`CONSUMERS` feed `/docs`, `/openapi.json`, the client, the MCP tools and the caller table,
and `tests/test_access_vector_parity.py` fails on drift. The rule for every option is
to reuse that and not add a second source of truth:

- Prose that describes *why* and *how to think* is hand-written, and kept free of facts that
  change (counts, route names, env vars).
- Anything that is a fact about the registry is either generated or checked against it.

| | Hand-written | Generated or checked against the registry | Drift check |
| --- | --- | --- | --- |
| A | README prose, AGENTS.md rules | Each capability row carries `<!-- covers: <domain> -->`. | The set of markers must equal the registry's domains. A new domain without a row fails. |
| B | README prose and diagrams, AGENTS.md code map | Each diagram node carries `%% covers: <caller slugs>`. | The union of markers must equal `CONSUMERS`. A new caller not on the diagram fails. |
| C | README (almost nothing to go stale), AGENTS.md rules | `llms.txt` is rendered from `ACCESS_VECTOR`, like `/openapi.json`. | Regenerate and diff, the same way the caller table is checked. The test fails on any diff. |

All three also keep the checks that already exist (`ReadmeContractTests`: no `/v1` routes in
the README, links to the live docs) and add two: relative links resolve, and the README
holds no install or environment detail.

[check_readme_facts.py](check_readme_facts.py) is a runnable version of these checks, built on
the real registries. `python docs/readme-prototypes/check_readme_facts.py a|b|c` passes today
and fails when a domain, a caller or `llms.txt` is changed without the matching edit. In
adoption it becomes cases in `ReadmeContractTests` and `render_llms_txt` moves next to
`docs_page.py` as a public `GET /llms.txt`.

### Recommendation

Adopt **B**, with C's `llms.txt` as a follow-up.

- B answers the three things asked for: what it is, what it is for, how to think about it.
  A reads as a feature list and C answers none of them on its own.
- B's checks are cheap and fail on the changes that matter (a new caller or action), while
  its prose has no facts that change.
- `llms.txt` is the one new generated artifact worth having. It is rendered from the same
  registry as the docs page, so it is another view of the same data, not a new method. The
  caveat: the proxy now sends `/docs` and `/openapi.json` to the sign-in page, so agents
  without a session get a redirect. The text of those files only helps agents that can reach
  them. The in-repo AGENTS.md works for every agent.

### Existing drift this surfaced

The current README says the docs page "does not require a login" and that the proxy "is not
behind Authentik forward-auth". The route now uses Authentik forward-auth for everything but
`/v1/*` and `/health`. The option READMEs do not state it, and the AGENTS.md files say only that
people sign in at the proxy.

## Research

- [AGENTS.md](https://agents.md): "a README for agents"; README stays concise for humans,
  AGENTS.md holds build steps, tests and conventions. Nearest file wins; treat it as living.
- [Evaluating AGENTS.md (arXiv 2602.11988)](https://arxiv.org/abs/2602.11988): context files
  rarely raise task success and raise cost by over 20%; repository overviews did not help
  agents. Instructions are followed, so keep AGENTS.md to non-obvious rules and commands.
  This is why none of the agent files restate the architecture or action lists.
- [llms.txt v2.1](https://llmstxt.org): a small Markdown index (H1, summary, link lists) so
  an agent can find the detail without crawling HTML.
- [Diátaxis](https://diataxis.fr) and its [explanation page](https://diataxis.fr/explanation/):
  tutorial, how-to, reference and explanation are four needs. The README is explanation and
  orientation; the generated docs page is reference.
- [Readme Driven Development](https://tom.preston-werner.com/2010/08/23/readme-driven-development.html):
  the README is where the idea is thought through, which is the case for B.
- [About READMEs (GitHub)](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-readmes)
  and [Make a README](https://www.makeareadme.com/): what a README usually covers; GitHub
  says longer documentation belongs elsewhere.
- [AGENTS.md vs README.md (Lockstep)](https://www.getlockstep.dev/blog/agents-md-vs-readme-md),
  [AGENTS.md vs README vs skills (fenbs)](https://fenbs.ai/blog/agents-md-vs-readme-vs-skills),
  [Addy Osmani on AGENTS.md](https://addyosmani.com/agents/15-agents-md/),
  [Adobe's repository harness guide](https://opensource.adobe.com/ai-repo-harness-guide/04-Harness-Components/):
  README is the human gateway, AGENTS.md the operating rules, link rather than copy,
  update both in the same PR.
- [Docs as code (Write the Docs)](https://www.writethedocs.org/guide/docs-as-code/) and
  [Hegemony's documentation system](https://hegemony.sh/docs/platform/development/documentation-system):
  generate reference from machine-readable sources and fail CI on a regeneration diff; bind
  prose to the code it describes with a checked map.
