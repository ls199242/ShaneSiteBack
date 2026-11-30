def register(r):
    @r.get("/")
    @r.get("/api/health")
    async def health(ctx):
        return {"ok": True, "name": "hiBack"}
