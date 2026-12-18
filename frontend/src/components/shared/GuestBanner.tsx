import Link from "@/components/shared/NavigationLink";

interface GuestBannerProps {
    remaining: number | null;
    quotaError: boolean;
    onRetry: () => void;
}

const actionClass = "inline-flex min-h-11 items-center rounded-xl px-3 py-2 text-xs font-semibold whitespace-nowrap";

export default function GuestBanner({ remaining, quotaError, onRetry }: GuestBannerProps) {
    const exhausted = remaining === 0;
    const message = quotaError ? "Sisa percobaan belum bisa diperiksa."
        : remaining === null ? "Memeriksa sisa percobaan…"
        : exhausted ? "Tiga percobaan telah digunakan. Masuk atau daftar untuk melanjutkan."
        : `Tersisa ${remaining} dari 3 percobaan analisis teks.`;

    return (
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 rounded-2xl border border-emerald-800/70 bg-emerald-950 p-3 shadow-xs md:p-4">
            <div className="flex flex-wrap items-center gap-2 md:gap-3">
                <span className="shrink-0 rounded-full bg-emerald-600 px-2.5 py-1 text-[11px] font-bold text-white">
                    MODE TAMU
                </span>
                <p aria-live="polite" className="text-xs leading-relaxed text-emerald-100 md:text-sm">{message}</p>
            </div>
            {quotaError && <button type="button" onClick={onRetry} className={`${actionClass} bg-white/10 text-white hover:bg-white/20`}>Coba lagi</button>}
            {exhausted && <div className="flex items-center gap-2">
                <Link href="/auth/login" className={`${actionClass} bg-emerald-600 text-white hover:bg-emerald-500`}>Masuk</Link>
                <Link href="/auth/register" className={`${actionClass} bg-white/10 text-white hover:bg-white/20`}>Daftar</Link>
            </div>}
        </div>
    );
}
