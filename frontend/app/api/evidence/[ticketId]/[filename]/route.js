const BACKEND_URL =
  process.env.BACKEND_URL ||
  (process.env.NEXT_PUBLIC_API_URL?.startsWith("http") ? process.env.NEXT_PUBLIC_API_URL : "") ||
  "http://127.0.0.1:8000";

export async function GET(_request, context) {
  const params = await context.params;
  const ticketId = String(params?.ticketId || "").replace(/[^a-zA-Z0-9_-]/g, "");
  const filename = String(params?.filename || "").replace(/[^a-zA-Z0-9_.-]/g, "");
  if (!ticketId || !filename) {
    return new Response("Invalid evidence path", { status: 400 });
  }
  try {
    const upstream = await fetch(
      `${BACKEND_URL}/support/tickets/${encodeURIComponent(ticketId)}/evidence/${encodeURIComponent(filename)}`,
      { cache: "no-store" }
    );
    if (!upstream.ok) {
      return new Response("Not found", { status: upstream.status });
    }
    const body = await upstream.arrayBuffer();
    return new Response(body, {
      status: 200,
      headers: {
        "Content-Type": upstream.headers.get("content-type") || "image/png",
        "Cache-Control": "no-store",
      },
    });
  } catch {
    return new Response("Backend evidence unavailable", { status: 502 });
  }
}
