import { createBrowserRouter } from 'react-router-dom';
import { AppShell } from './layouts/AppShell';
import { HomePage } from './pages/Home';
import { LibraryPage } from './pages/Library';
import { ArticlesPage } from './pages/Articles';
import { ArticlePage } from './pages/Article';
import { LocalImportsPage } from './pages/LocalImports';
import { ImportPage } from './pages/Import';
import { SettingsPage } from './pages/Settings';
import { TasksPage } from './pages/Tasks';
import { AccountPage } from './pages/Account';

export const router = createBrowserRouter([
  {
    element: <AppShell />,
    children: [
      { index: true, element: <HomePage /> },
      { path: 'imports', element: <LocalImportsPage /> },
      { path: 'library', element: <LibraryPage /> },
      { path: 'library/:creatorId', element: <ImportPage /> },
      { path: 'articles', element: <ArticlesPage /> },
      { path: 'articles/:id', element: <ArticlePage /> },
      { path: 'tasks', element: <TasksPage /> },
      { path: 'import/:creatorId', element: <ImportPage /> },
      { path: 'settings', element: <SettingsPage /> },
      { path: 'account', element: <AccountPage /> },
    ],
  },
]);
