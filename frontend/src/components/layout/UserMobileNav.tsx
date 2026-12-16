"use client";

import type { Ref } from "react";
import { History, Menu, MessageSquare, UserCircle } from "lucide-react";
import AIAnalysisIcon from "@/components/shared/AIAnalysisIcon";
import NavigationLink from "@/components/shared/NavigationLink";

const destinations = [
    { href: "/", label: "Deteksi", icon: AIAnalysisIcon },
    { href: "/history", label: "Riwayat", icon: History },
    { href: "/feedback", label: "Feedback", icon: MessageSquare },
    { href: "/profile", label: "Profil", icon: UserCircle },
];

const itemClass = "flex min-h-12 min-w-0 flex-col items-center justify-center gap-0.5 rounded-xl px-0.5 py-1 text-[11px] leading-tight motion-safe:transition-colors focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-emerald-600";
const activeClass = "bg-emerald-100/85 font-bold text-emerald-900";
const inactiveClass = "font-medium text-slate-600 active:bg-emerald-50";

interface UserMobileNavProps {
    pathname: string;
    menuOpen: boolean;
    menuTriggerRef: Ref<HTMLButtonElement>;
    onOpenMenu: () => void;
}

export default function UserMobileNav({ pathname, menuOpen, menuTriggerRef, onOpenMenu }: UserMobileNavProps) {
    const menuActive = menuOpen || pathname === "/settings" || pathname === "/help";

    return (
        <nav
            aria-label="Navigasi utama ponsel"
            className="relative z-20 grid shrink-0 grid-cols-5 gap-1 border-t border-emerald-200/65 bg-white/95 px-3 pt-1.5 pb-[max(0.375rem,env(safe-area-inset-bottom))] shadow-[0_-6px_24px_-15px_rgba(6,78,59,0.36)] backdrop-blur-xl md:hidden"
        >
            {destinations.map(({ href, label, icon: Icon }) => {
                const active = pathname === href;
                return (
                    <NavigationLink
                        key={href}
                        href={href}
                        aria-current={active ? "page" : undefined}
                        className={`${itemClass} ${active ? activeClass : inactiveClass}`}
                    >
                        <Icon aria-hidden="true" className="size-5" />
                        <span>{label}</span>
                    </NavigationLink>
                );
            })}
            <button
                ref={menuTriggerRef}
                type="button"
                aria-controls="user-navigation"
                aria-expanded={menuOpen}
                aria-haspopup="dialog"
                onClick={onOpenMenu}
                className={`${itemClass} ${menuActive ? activeClass : inactiveClass}`}
            >
                <Menu aria-hidden="true" className="size-5" />
                <span>Menu</span>
            </button>
        </nav>
    );
}
