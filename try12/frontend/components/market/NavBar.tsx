"use client";
import { CandlestickChart, Activity, FlaskConical, BookOpen, ListChecks, LayoutDashboard } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";

const LINKS = [
  { href: "/workspace", icon: LayoutDashboard, label: "Workspace" },
  { href: "/",        icon: CandlestickChart, label: "Market"       },
  { href: "/trading", icon: Activity, label: "Trading"      },
  { href: "/backtest", icon: FlaskConical, label: "Strategy Lab"    },
  { href: "/study",   icon: BookOpen, label: "Study" },
  { href: "/regime",  icon: ListChecks, label: "Activity"       },
];

export function NavBar() {
  const pathname = usePathname();

  return (
    <nav aria-label="Primary" className="primary-nav flex flex-wrap items-center md:flex-nowrap gap-1 whitespace-nowrap border-b border-border bg-surface px-2 sm:px-4">
      <Link href="/workspace" aria-label="TradeMatrix workspace"
        className="flex w-full shrink-0 items-center gap-2 px-2 pt-2 md:mr-3 md:w-auto md:p-0">
        <svg aria-hidden="true" viewBox="0 0 32 32" className="size-6 md:size-8">
          <rect width="32" height="32" rx="8" fill="#52e3c4" />
          <path fill="#081b2b" d="M4 8h10v3.5h-3.3V24H7.3V11.5H4zM14 24V8h3.2l4 6 3.8-6h3v16h-3.4V14l-3.5 5.2-3.7-5.2v10z" />
        </svg>
        <span className="text-base font-semibold tracking-tight text-text-1">Trade<span className="text-teal-300">Matrix</span></span>
      </Link>

      <ul className="flex w-full items-stretch justify-between sm:w-auto sm:gap-1">
        {LINKS.map(({ href, label, icon: Icon }) => {
          const active = href === "/" ? pathname === "/" : pathname.startsWith(href);
          return (
            <li key={href} className="flex">
              <Link href={href} className="nav-link" aria-current={active ? "page" : undefined}>
                <Icon size={16} aria-hidden="true" className="sm:hidden lg:block" />{label}
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}
