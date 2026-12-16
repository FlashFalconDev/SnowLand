import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { NotificationProvider } from './admin/context'
import OperationsHubPage from './admin/pages/OperationsHubPage'
import './index.css'
ReactDOM.createRoot(document.getElementById('root')!).render(
  <QueryClientProvider client={new QueryClient()}><BrowserRouter><NotificationProvider><OperationsHubPage initialTab="insurance" fixed /></NotificationProvider></BrowserRouter></QueryClientProvider>)
