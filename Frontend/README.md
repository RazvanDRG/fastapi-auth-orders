# Frontend

React + TypeScript frontend for `fastapi-auth-orders`.

## Highlights

- clean structure, not a single-file demo
- role-aware navigation based on backend RBAC
- token persistence + automatic refresh flow
- order, inventory and user admin flows covered in the UI
- admin metrics view and service integration console included

## Start

```bash
npm install
cp .env.example .env
npm run dev
```

Set `VITE_API_BASE_URL` to your FastAPI backend, usually:

```env
VITE_API_BASE_URL=http://localhost:8000
```

## Pages

- `/login`
- `/register`
- `/forgot-password`
- `/reset-password`
- `/dashboard`
- `/profile`
- `/orders`
- `/inventory` (admin and service)
- `/integrations` (service only)
- `/admin` (admin only)
- `/metrics` (admin only)
