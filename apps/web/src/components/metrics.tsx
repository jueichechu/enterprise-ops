import type { Icon } from "@tabler/icons-react";

export function Metrics({ items }: { items: [Icon, string, number | string, string][] }) {
  return <div className="metrics">
    {items.map(([Symbol, title, value, detail]) => <div key={title}>
      <div className="line"><Symbol size={16} />{title}</div>
      <div className="metric">{value}</div>
      <p className="subtle">{detail}</p>
    </div>)}
  </div>;
}
