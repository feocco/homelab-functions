# homelab-functions

**The homelab's shared switchboard.** When an app or an assistant in the house needs to
do something that other apps need too, it asks homelab-functions instead of building its
own version.

It sits in the middle of the homelab and does a small number of jobs well:

| It lets a caller... | So that... |
| --- | --- |
| **Notify a person** and collect their answer | An assistant can ask "approve this fix?" and get a one-tap reply on a phone instead of a wall of text. <!-- covers: Notifications --> |
| **Collect feedback** from any app | Every screen and every notification can have a "this was wrong" button that lands in one place. <!-- covers: Feedback --> |
| **See what is running** | A health checker or an agent can learn about every service in the homelab without reading its configuration. <!-- covers: Catalog --> |
| **Report on a household task** | Laundry, plants, meal plans and other small automations leave one consistent trail of "it ran, here is what happened". <!-- covers: Workflow reports --> |
| **Watch paid API balances** | One push when a provider runs low or out, instead of an app quietly failing a week later. <!-- covers: Credits --> |
| **Review code as a bot** | An automated reviewer can leave comments on a pull request under its own identity, never a person's. <!-- covers: Pull request reviews --> |
| **Catch up by voice** | A spoken summary of the latest status can be played on a phone. <!-- covers: Catch-up --> |
| **Relay a voice note** from a wearable | A ring on someone's finger can hand a spoken thought to an assistant. <!-- covers: Pebble ring --> |

## How to think about it

homelab-functions is a **menu, not a pipe**. It offers a fixed list of named actions, each
one a thing several callers genuinely need. It does not forward arbitrary requests to
Home Assistant, and it never will, because that would turn a small token into the keys to
the house.

If you want something new, the question is: *do several callers need this exact
behavior?* If yes, it becomes an action. If not, the caller talks to Home Assistant
directly.

## Where to go next

- **Browse every action with examples:** the [live reference](https://homelab-functions.home.feocco.com/docs).
  It is generated from the running service, so it is always current.
- **Understand the design:** [docs/architecture.md](../../architecture.md) explains why the
  service is shaped this way.
- **Work on the code, or you are an agent:** read [AGENTS.md](AGENTS.md).
