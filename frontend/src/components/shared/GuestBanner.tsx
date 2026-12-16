import Link from "@/components/shared/NavigationLink";

export default function GuestBanner() {
    return (
        <div className="bg-emerald-950 border border-emerald-800/70 rounded-2xl p-4 justify-between gap-3 shadow-xs max-md:grid max-md:grid-cols-[1fr_auto] max-md:items-center max-md:gap-y-1.5 max-md:p-3 md:flex md:items-center">
            <div className="flex items-center gap-3 min-w-0 max-md:contents">
                <span className="bg-emerald-600 text-white text-[11px] font-bold px-2.5 py-1 rounded-full shrink-0 whitespace-nowrap max-md:col-start-1 max-md:row-start-1 max-md:justify-self-start">
                    MODE TAMU
                </span>
                <p className="text-xs md:text-sm text-emerald-100 leading-relaxed max-md:col-span-2 max-md:row-start-2">
                    Anda dapat menjelajahi tampilan web. Masuk untuk menjalankan deteksi dan menyimpan riwayat pribadi.
                </p>
            </div>
            <Link href="/auth/login" className="text-xs bg-emerald-600 hover:bg-emerald-500 text-white font-semibold px-4 py-2 rounded-xl transition shrink-0 whitespace-nowrap max-md:col-start-2 max-md:row-start-1 max-md:inline-flex max-md:min-h-11 max-md:items-center">
                Masuk Akun
            </Link>
        </div>
    );
}
