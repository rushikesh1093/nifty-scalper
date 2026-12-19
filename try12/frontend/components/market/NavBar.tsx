"use client";
import { CandlestickChart, Activity, FlaskConical, BookOpen, ListChecks, TrendingUp, Columns2, ArrowUpRight } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";

const LINKS = [
  { href: "/",        icon: CandlestickChart, label: "Market"       },
  { href: "/trading", icon: Activity, label: "Trading"      },
  { href: "/backtest", icon: FlaskConical, label: "Strategy Lab"    },
  { href: "/study",   icon: BookOpen, label: "Study" },
  { href: "/regime",  icon: ListChecks, label: "Activity"       },
];

export function NavBar() {
  const pathname = usePathname();

  return (
    <nav aria-label="Primary" className="primary-nav flex items-center gap-1 whitespace-nowrap border-b border-border bg-surface px-2 sm:px-4">
      {/* Logo */}
      <div className="mr-3 hidden shrink-0 items-center gap-2.5 md:flex">
        <div
          aria-hidden="true"
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-500 text-[11px] font-bold text-text-1"
        >
          <TrendingUp size={21} />
        </div>
        <span className="text-[16px] font-semibold tracking-tight text-text-1">Nifty Scalper</span>
      </div>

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
        <li className="flex">
          <a href="http://127.0.0.1:8020/" className="nav-link" aria-label="Paper monitor">
            <Activity size={16} aria-hidden="true" className="sm:hidden lg:block" />Monitor
          </a>
        </li>
      </ul>
      <a href="http://127.0.0.1:8018/" className="compare-link" aria-label="Forward test · compare paper accounts">
        <Columns2 size={16} aria-hidden="true" />
        <span>Forward<span className="hidden lg:inline"> test</span></span>
        <ArrowUpRight size={14} className="hidden lg:block" aria-hidden="true" />
      </a>
    </nav>
  );
}
