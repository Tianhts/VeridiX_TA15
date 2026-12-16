"use client";

import { Component, type Ref } from "react";
import { History, Menu, MessageSquare, UserCircle } from "lucide-react";
import AIAnalysisIcon from "@/components/shared/AIAnalysisIcon";
import NavigationLink from "@/components/shared/NavigationLink";

const destinations = [
    { href: "/", label: "Deteksi", icon: AIAnalysisIcon },
    { href: "/history", label: "Riwayat", icon: History },
    { href: "/feedback", label: "Feedback", icon: MessageSquare },
    { href: "/profile", label: "Profil", icon: UserCircle },
];

interface UserMobileNavProps {
    pathname: string;
    menuOpen: boolean;
    menuTriggerRef: Ref<HTMLButtonElement>;
    onOpenMenu: () => void;
}

export default class UserMobileNav extends Component<UserMobileNavProps> {
    render() {
        const { pathname, menuOpen, menuTriggerRef, onOpenMenu } = this.props;
        const menuActive = menuOpen || pathname === "/settings" || pathname === "/help";

        return (
            <nav className="user-mobile-nav" aria-label="Navigasi utama ponsel">
                {destinations.map(({ href, label, icon: Icon }) => (
                    <NavigationLink
                        key={href}
                        href={href}
                        aria-current={pathname === href ? "page" : undefined}
                    >
                        <Icon aria-hidden="true" className="size-5" />
                        <span>{label}</span>
                    </NavigationLink>
                ))}
                <button
                    ref={menuTriggerRef}
                    type="button"
                    aria-controls="user-navigation"
                    aria-expanded={menuOpen}
                    aria-haspopup="dialog"
                    data-active={menuActive || undefined}
                    onClick={onOpenMenu}
                >
                    <Menu aria-hidden="true" className="size-5" />
                    <span>Menu</span>
                </button>
            </nav>
        );
    }
}
