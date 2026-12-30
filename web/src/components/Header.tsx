import type { ReactNode } from "react";
import Link from "./Link";

interface Props { section?: "books" | "models"; email?: string; onSignOut: () => void; bell?: ReactNode }

export default function Header({ section = "books", email, onSignOut, bell }: Props) {
  return (
    <header className="header">
      <h1><Link href="/">Lit Library</Link></h1>
      <nav className="section-switch" aria-label="Library section">
        <Link href="/" aria-current={section === "books" ? "page" : undefined}>Books</Link>
        <Link href="/models" aria-current={section === "models" ? "page" : undefined}>Models</Link>
      </nav>
      <div className="header-right">
        <Link href="/settings" className="settings-link" aria-label="Settings" title="Settings">⚙</Link>
        {bell}
        {email && <span className="who">{email}</span>}
        <button className="btn secondary" onClick={onSignOut}>Sign out</button>
      </div>
    </header>
  );
}
