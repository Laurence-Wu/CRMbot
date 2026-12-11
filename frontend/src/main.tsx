import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import { MobileInbox } from './pages/MobileInbox';
import './index.css';

const mobile = window.location.pathname.replace(/\/+$/, '') === '/mobile';
ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    {mobile ? <MobileInbox /> : <App />}
  </React.StrictMode>
);
