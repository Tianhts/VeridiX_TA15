"use client";

import { useEffect, useState } from "react";
import { apiClient } from "@/lib/apiClient";

type TrialSummary = { total_completed: number; recent_completed_at: string[] };

const wibDate = new Intl.DateTimeFormat("id-ID", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Jakarta" });

function isTrialSummary(value: unknown): value is TrialSummary {
    const data = value as Partial<TrialSummary> | null;
    const total = data?.total_completed;
    return typeof total === "number" && Number.isSafeInteger(total) && total >= 0 &&
        Array.isArray(data?.recent_completed_at) && data.recent_completed_at.length === Math.min(total, 5) &&
        data.recent_completed_at.every(time => typeof time === "string" && /(?:Z|[+-]\d{2}:\d{2})$/.test(time) &&
            Number.isFinite(Date.parse(time)));
}

export default function GuestTrialSummary() {
    const [data, setData] = useState<TrialSummary | "error" | null>(null);
    const [revision, setRevision] = useState(0);

    useEffect(() => {
        const controller = new AbortController();
        const { signal } = controller;
        apiClient.get<unknown>("/api/v1/admin/trials", { signal }).then(({ data }) => {
            if (!signal.aborted) setData(isTrialSummary(data) ? data : "error");
        }).catch(() => {
            if (!signal.aborted) setData("error");
        });
        return () => controller.abort();
    }, [revision]);

    return (
        <section className="rounded-3xl border border-slate-200/80 bg-white p-4 shadow-2xs sm:p-6">
            <div className="flex flex-wrap items-center justify-between gap-3">
                <h2 className="text-base font-bold text-slate-900">Uji Coba Tamu</h2>
                <button type="button" disabled={data === null} aria-label="Muat ulang uji coba tamu" onClick={() => {
                    setData(null);
                    setRevision(current => current + 1);
                }} className="rounded-xl border border-emerald-100 bg-emerald-50 px-3 py-1.5 text-xs font-semibold text-emerald-800 hover:bg-emerald-100 disabled:opacity-50">
                    Muat ulang
                </button>
            </div>
            {data === null ? <p role="status" className="mt-2 text-sm text-slate-600">Memuat uji coba tamu…</p> :
                data === "error" ? <p role="alert" className="mt-2 text-sm text-rose-800">Data uji coba tamu belum tersedia.</p> : (
                    <>
                        <p className="mt-2 text-sm text-slate-600">
                            <strong className="mr-1 text-2xl text-slate-900">{data.total_completed.toLocaleString("id-ID")}</strong> analisis selesai
                        </p>
                        {data.recent_completed_at.length > 0 && (
                            <ul aria-label="Analisis tamu terbaru" className="mt-3 divide-y divide-slate-100 border-t border-slate-100">
                                {data.recent_completed_at.map((time, index) => (
                                    <li key={`${time}-${index}`} className="flex flex-wrap justify-between gap-2 py-2 text-xs text-slate-600">
                                        <span className="font-semibold text-slate-900">Tamu</span>
                                        <time dateTime={time}>{wibDate.format(new Date(time))} WIB</time>
                                    </li>
                                ))}
                            </ul>
                        )}
                    </>
                )}
        </section>
    );
}
