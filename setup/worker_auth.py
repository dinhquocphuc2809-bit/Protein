"""Per-app authentication runs before all worker routes, including health."""
import hmac
import re
from fastapi.responses import JSONResponse


def protect(web, token, nonce, provider):
    if not re.fullmatch(r'ov-[a-f0-9]{64}',token) or not re.fullmatch(r'[a-f0-9]{64}',nonce):
        raise ValueError('Invalid worker authentication configuration')
    health=next(route for route in web.routes if route.path=='/v1/health')
    original=health.endpoint
    async def paired_health():
        value=await original()
        return {**value,'setup_nonce':nonce,'provider':provider}
    # Replace through a new route so FastAPI's captured dependant also updates.
    web.routes.remove(health)
    web.add_api_route('/v1/health',paired_health,methods=['GET'])
    @web.middleware('http')
    async def authenticate(request,call_next):
        supplied=request.headers.get('authorization','')
        if len(supplied)>100 or not hmac.compare_digest(supplied.encode('utf8'),('Bearer '+token).encode('ascii')):
            return JSONResponse({'detail':'Worker authentication required'},401,headers={'Cache-Control':'no-store'})
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        return response
    return web
