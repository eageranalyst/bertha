"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

// Each settings area is its own page. Models covers every provider, local and hosted.
const SUBTABS = [
  { href: "/settings/agent", label: "Agent" },
  { href: "/settings/models", label: "Models" },
  { href: "/settings/review", label: "Code review" },
  { href: "/settings/security", label: "Security checkup" },
];

/** The same main and detail-pane frame as the other sections, with the settings areas as subtabs. */
export default function SettingsLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  return (
    <main>
      <section id="detail-pane">
        <nav className="subtabs" aria-label="Settings sections">
          {SUBTABS.map((t) => {
            const active = pathname.startsWith(t.href);
            return (
              <Link
                key={t.href}
                href={t.href}
                className={"subtab" + (active ? " active" : "")}
                aria-current={active ? "page" : undefined}
              >
                {t.label}
              </Link>
            );
          })}
        </nav>
        {children}
      </section>
    </main>
  );
}
