// English catalog: the source of truth for message keys.
// Every other locale must have exactly the same keys (enforced by the type checker).
const en = {
  app: {
    name: "Ferryway",
    tagline: "Backup, restore and migration of Docker stacks",
  },
  nav: {
    overview: "Overview",
  },
  overview: {
    title: "Overview",
    empty: "No nodes yet.",
  },
};

export type MessageSchema = typeof en;
export default en;
