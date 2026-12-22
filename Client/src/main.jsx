import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'
import NavbarDevPage from './components/NavbarDevPage.jsx'

const isNavbarDev = typeof window !== 'undefined' && window.location.pathname === '/dev/navbar'

createRoot(document.getElementById('root')).render(
  <StrictMode>
    {isNavbarDev ? <NavbarDevPage /> : <App />}
  </StrictMode>,
)
