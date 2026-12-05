import { useCallback, useEffect, useRef, useState } from 'react';
import Sidebar from './components/Sidebar';
import ChatInterface from './components/ChatInterface';
import { api } from './api';
import './App.css';

const selectedFromUrl = () => /^#chat\/([a-f0-9-]{36})$/i.exec(window.location.hash)?.[1] || null;

function App() {
  const [conversations, setConversations] = useState([]);
  const [selected, setSelected] = useState(selectedFromUrl);
  const [chats, setChats] = useState({});
  const [busy, setBusy] = useState({});
  const [errors, setErrors] = useState({});
  const runs = useRef(new Set());
  const versions = useRef(new Map());

  const loadList = useCallback(async () => {
    try {
      setConversations(await api.listConversations());
    } catch (e) {
      console.error('Failed to load conversations:', e);
    }
  }, []);
  useEffect(() => { loadList(); }, [loadList]);

  useEffect(() => {
    if (!selected || runs.current.has(selected)) return;
    let cancelled = false;
    const version = versions.current.get(selected);
    api.getConversation(selected).then(chat => {
      if (!cancelled && version === versions.current.get(selected)) {
        setChats(prev => ({ ...prev, [selected]: chat }));
      }
    }).catch(e => {
      if (!cancelled) setErrors(prev => ({ ...prev, [selected]: e.message }));
    });
    return () => { cancelled = true; };
  }, [selected]);

  const select = (id) => {
    window.history.replaceState(null, '', '#chat/' + id);
    setSelected(id);
  };

  const create = async () => {
    try {
      const chat = await api.createConversation();
      setChats(prev => ({ ...prev, [chat.id]: chat }));
      setConversations(prev => [{ ...chat, message_count: 0 }, ...prev]);
      select(chat.id);
    } catch (e) {
      setErrors(prev => ({ ...prev, [selected]: e.message }));
    }
  };

  const send = async (content) => {
    const id = selected;
    if (!chats[id] || runs.current.has(id)) return;
    runs.current.add(id);
    versions.current.set(id, (versions.current.get(id) || 0) + 1);
    setBusy(prev => ({ ...prev, [id]: true }));
    setErrors(prev => ({ ...prev, [id]: '' }));
    const update = (fn) => setChats(prev => ({ ...prev, [id]: fn(prev[id]) }));
    update(chat => ({ ...chat, messages: [...chat.messages, { role: 'user', content },
      { role: 'assistant', loading: {}, stage1: null, stage2: null, stage3: null }] }));
    try {
      await api.sendMessageStream(id, content, (type, event) => {
        const match = /^(stage[123])_(start|complete)$/.exec(type);
        if (!match) return;
        const [, stage, action] = match;
        update(chat => {
          const last = chat.messages.at(-1);
          const next = { ...last, loading: { ...last.loading, [stage]: action === 'start' } };
          if (action === 'complete') next[stage] = event.data;
          if (event.metadata) next.metadata = event.metadata;
          return { ...chat, messages: [...chat.messages.slice(0, -1), next] };
        });
      });
    } catch (e) {
      setErrors(prev => ({ ...prev, [id]: e.message }));
    } finally {
      try {
        const saved = await api.getConversation(id);
        setChats(prev => ({ ...prev, [id]: saved }));
      } catch (e) {
        setErrors(prev => ({ ...prev, [id]: e.message }));
      }
      runs.current.delete(id);
      setBusy(prev => ({ ...prev, [id]: false }));
      loadList();
    }
  };

  return (
    <div className="app">
      <Sidebar conversations={conversations} currentConversationId={selected}
        onSelectConversation={select} onNewConversation={create} />
      <ChatInterface key={selected} conversation={chats[selected]} onSendMessage={send}
        isLoading={!!busy[selected]} error={errors[selected]} />
    </div>
  );
}

export default App;
