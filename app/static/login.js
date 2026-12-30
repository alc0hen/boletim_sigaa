        const FIXED_INST = {
            value: 'UFAL',
            acronym: 'UFAL',
            name: 'UFAL',
            full: 'Universidade Federal de Alagoas',
            color: '#3b82f6',
            url: 'https://sigaa.sig.ufal.br'
        };

        const instNameHeader = document.getElementById('instNameHeader');
        if (instNameHeader) {
            instNameHeader.textContent = `Acesso Institucional // ${FIXED_INST.name}`;
        }
        document.documentElement.style.setProperty('--inst-accent', FIXED_INST.color);
        try { localStorage.setItem('last_institution', FIXED_INST.value); } catch (e) {}

        // Avisa quando o SIGAA da UFAL está fora do ar.
        let statusRequestId = 0;

        // segundos -> "há 40 segundos" / "há 12 minutos" / "há 2h05" / "há 1 dia"
        function tempoDecorrido(segundos) {
            const s = Math.max(0, Math.floor(segundos));
            if (s < 60) return 'há ' + s + (s === 1 ? ' segundo' : ' segundos');
            const m = Math.floor(s / 60);
            if (m < 60) return 'há ' + m + (m === 1 ? ' minuto' : ' minutos');
            const h = Math.floor(m / 60);
            if (h < 24) {
                const resto = m % 60;
                return 'há ' + h + 'h' + (resto ? String(resto).padStart(2, '0') : '');
            }
            const d = Math.floor(h / 24);
            return 'há ' + d + (d === 1 ? ' dia' : ' dias');
        }

        async function checkInstitutionStatus(inst) {
            const el = document.getElementById('sigaa-status-alert');
            if (!el || !inst) return;
            const myId = ++statusRequestId;
            el.style.display = 'none';
            try {
                const resp = await fetch('/api/sigaa/status?institution=' + encodeURIComponent(inst.value));
                if (!resp.ok) return;
                const data = await resp.json();
                if (myId !== statusRequestId) return;
                if (data && data.online === false) {
                    const desde = (typeof data.offline_for === 'number')
                        ? '<span class="alert-meta">Problema detectado ' + tempoDecorrido(data.offline_for) + '.</span>'
                        : '';
                    el.innerHTML = '<strong>O SIGAA da ' + inst.name + ' parece estar fora do ar.</strong><br>'
                        + 'Isso é um problema na própria instituição, não no Boletim App. '
                        + 'Você ainda pode tentar entrar, mas o login provavelmente vai falhar.'
                        + desde;
                    el.style.display = 'block';
                }
            } catch (e) { /* silencioso: nunca atrapalhar o login */ }
        }

        checkInstitutionStatus(FIXED_INST);

        document.getElementById('login-form').addEventListener('submit', function (e) {
            let hasError = false;

            ['usernameField', 'passwordField'].forEach(id => {
                const group = document.getElementById(id);
                if (!group) return;
                group.classList.remove('invalid');
                void group.offsetWidth;
            });

            if (!document.getElementById('username').value.trim()) {
                document.getElementById('usernameField').classList.add('invalid');
                hasError = true;
            }
            if (!document.getElementById('password').value) {
                document.getElementById('passwordField').classList.add('invalid');
                hasError = true;
            }

            if (hasError) {
                e.preventDefault();
                return;
            }

            document.getElementById('login-overlay').classList.add('active');
        });

        document.getElementById('username').addEventListener('input', () => {
            document.getElementById('usernameField').classList.remove('invalid');
        });
        document.getElementById('password').addEventListener('input', () => {
            document.getElementById('passwordField').classList.remove('invalid');
        });
