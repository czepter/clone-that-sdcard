export function Brand({ large = false }: { large?: boolean }) {
  return (
    <span className={`flex items-center gap-2 font-semibold ${large ? "text-lg" : ""}`}>
      <img src="/icon.svg" alt="" width={28} height={28} className={large ? "size-8 rounded-lg" : "size-7 rounded-md"} />
      <span>Card ingest</span>
    </span>
  )
}
