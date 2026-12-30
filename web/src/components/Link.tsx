import type { MouseEvent, ReactNode } from "react";
import { navigate } from "../route";

interface Props {
  href: string;
  className?: string;
  onClick?: () => void;
  children: ReactNode;
  "aria-label"?: string;
  title?: string;
  "aria-current"?: "page";
}

export default function Link({ href, className, onClick, children, "aria-label": ariaLabel, title, "aria-current": ariaCurrent }: Props) {
  function handle(e: MouseEvent<HTMLAnchorElement>) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    onClick?.();
    navigate(href);
  }
  return <a href={href} className={className} aria-label={ariaLabel} aria-current={ariaCurrent} title={title} onClick={handle}>{children}</a>;
}
