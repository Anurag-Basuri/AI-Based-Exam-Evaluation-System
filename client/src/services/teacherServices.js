import { apiClient, ApiError, parseAxiosError, safeApiCall } from './api.js';

// Re-export so UI components importing from teacherServices still work
export { safeApiCall };

// Safe raw helpers
const safe = async promise => {
	try {
		return await promise;
	} catch (e) {
		throw parseAxiosError(e);
	}
};

// Fallback helpers (match studentServices)
const tryGet = async (urls, config) => {
	let lastErr;
	for (const url of Array.isArray(urls) ? urls : [urls]) {
		try {
			const u = typeof url === 'function' ? url() : url;
			return await apiClient.get(u, config);
		} catch (e) {
			lastErr = e;
		}
	}
	throw parseAxiosError(lastErr);
};

const tryPost = async (urls, body, config) => {
	let lastErr;
	for (const url of Array.isArray(urls) ? urls : [urls]) {
		try {
			const u = typeof url === 'function' ? url() : url;
			return await apiClient.post(u, body, config);
		} catch (e) {
			lastErr = e;
		}
	}
	throw parseAxiosError(lastErr);
};

const tryPatch = async (urls, body, config) => {
	let lastErr;
	for (const url of Array.isArray(urls) ? urls : [urls]) {
		try {
			const u = typeof url === 'function' ? url() : url;
			return await apiClient.patch(u, body, config);
		} catch (e) {
			lastErr = e;
		}
	}
	throw parseAxiosError(lastErr);
};

const tryPut = async (urls, body, config) => {
	let lastErr;
	for (const url of Array.isArray(urls) ? urls : [urls]) {
		try {
			const u = typeof url === 'function' ? url() : url;
			return await apiClient.put(u, body, config);
		} catch (e) {
			lastErr = e;
		}
	}
	throw parseAxiosError(lastErr);
};

// Delete with fallback URLs
const tryDelete = async (urls, config) => {
	let lastErr;
	for (const url of Array.isArray(urls) ? urls : [urls]) {
		try {
			const u = typeof url === 'function' ? url() : url;
			return await apiClient.delete(u, config);
		} catch (e) {
			lastErr = e;
		}
	}
	throw parseAxiosError(lastErr);
};

// Endpoints (server-aligned)
const EP = {
	// Exams
	exams: '/api/v1/exams/my',
	examById: id => `/api/v1/exams/${encodeURIComponent(id)}`,
	examCreate: '/api/v1/exams/create',
	examStats: '/api/v1/exams/stats',
	examUpdate: id => `/api/v1/exams/${encodeURIComponent(id)}/update`,
	examDelete: id => `/api/v1/exams/${encodeURIComponent(id)}`,
	examPublish: id => `/api/v1/exams/${encodeURIComponent(id)}/publish`,
	examDuplicate: id => `/api/v1/exams/${encodeURIComponent(id)}/duplicate`,
	examSetQuestions: id => `/api/v1/exams/${encodeURIComponent(id)}/questions/set`,
	examAddQuestions: id => `/api/v1/exams/${encodeURIComponent(id)}/questions`,
	examRemoveQuestions: id => `/api/v1/exams/${encodeURIComponent(id)}/questions/remove`,
	examReorder: id => `/api/v1/exams/${encodeURIComponent(id)}/reorder`,
	examEndNow: id => `/api/v1/exams/${encodeURIComponent(id)}/end-now`,
	examCancel: id => `/api/v1/exams/${encodeURIComponent(id)}/cancel`,
	examExtend: id => `/api/v1/exams/${encodeURIComponent(id)}/extend`,
	examRegenerateCode: id => `/api/v1/exams/${encodeURIComponent(id)}/regenerate-code`,

	// Questions
	questions: '/api/v1/questions/my',
	questionCreate: '/api/v1/questions/create',
	questionBulkCreate: '/api/v1/questions/bulk',
	questionById: id => `/api/v1/questions/${encodeURIComponent(id)}`,
	questionUpdate: id => `/api/v1/questions/${encodeURIComponent(id)}/update`,
	questionDelete: id => `/api/v1/questions/${encodeURIComponent(id)}`,

	// Submissions
	submissionsByExam: examId => `/api/v1/submissions/exam/${encodeURIComponent(examId)}`,
	submissionForGrading: id => `/api/v1/submissions/teacher/${encodeURIComponent(id)}`,
	submissionEvalUpdate: id => `/api/v1/submissions/${encodeURIComponent(id)}/evaluate`,
	publishSingle: id => `/api/v1/submissions/${id}/publish`,
	publishAll: examId => `/api/v1/submissions/exam/${examId}/publish-all`,

	// Issues
	issues: '/api/v1/issues/all',
	issueById: id => `/api/v1/issues/${id}`,
	issueResolve: id => `/api/v1/issues/${id}/resolve`,
	issueStatus: id => `/api/v1/issues/${id}/status`,
	issueAddNote: id => `/api/v1/issues/${id}/notes`,
	issueBulkResolve: '/api/v1/issues/bulk-resolve',

	// Profile
	teacherUpdate: '/api/v1/teachers/update',
	teacherChangePassword: '/api/v1/teachers/change-password',
	teacherDashboardStats: '/api/v1/teachers/dashboard-stats',

	// Classrooms
	classrooms: '/api/v1/classrooms/my',
	classroomCreate: '/api/v1/classrooms',
	classroomById: id => `/api/v1/classrooms/${id}`,
	classroomUploadMaterial: id => `/api/v1/classrooms/${id}/materials`,
	classroomDeleteMaterial: (id, materialId) => `/api/v1/classrooms/${id}/materials/${materialId}`,
	classroomApprove: (id, studentId) => `/api/v1/classrooms/${id}/approve/${studentId}`,
	classroomReject: (id, studentId) => `/api/v1/classrooms/${id}/reject/${studentId}`,
	classroomDelete: id => `/api/v1/classrooms/${id}`,
	classroomResetJoinCode: id => `/api/v1/classrooms/${id}/join-code`,
};

// Normalizers
const normalizeExam = e => {
	const enrolled =
		e?.enrolledCount ??
		e?.enrolled ??
		(Array.isArray(e?.students) ? e.students.length : undefined) ??
		(Array.isArray(e?.enrollments) ? e.enrollments.length : 0);

	const submissions =
		e?.submissionCount ??
		e?.submissionsCount ??
		(Array.isArray(e?.submissions) ? e.submissions.length : 0);

	// Derive time and dynamic status (live/scheduled) for better UX
	const startMs = e?.startTime ? new Date(e.startTime).getTime() : (e?.startMs ?? null);
	const endMs = e?.endTime ? new Date(e.endTime).getTime() : (e?.endMs ?? null);
	const rawStatus = String(e?.status ?? 'draft').toLowerCase();
	let derivedStatus = rawStatus;
	if (rawStatus === 'active' && startMs && endMs) {
		const now = Date.now();
		if (now < startMs) derivedStatus = 'scheduled';
		else if (now >= startMs && now <= endMs) derivedStatus = 'live';
		else if (now > endMs) derivedStatus = 'completed';
	}

	// Safe date formatter
	const formatDate = dateVal => {
		if (!dateVal) return '—';
		const d = new Date(dateVal);
		return isNaN(d.getTime()) ? '—' : d.toLocaleString();
	};

	return {
		id: String(e?._id ?? e?.id ?? ''),
		title: e?.title ?? 'Untitled Exam',
		description: e?.description ?? '',
		instructions: e?.instructions ?? '',
		duration: e?.duration ?? 0,
		status: rawStatus,
		derivedStatus,
		searchId: e?.searchId ?? e?.search_id ?? '',
		startTime: e?.startTime ?? null,
		endTime: e?.endTime ?? null,
		startAt: formatDate(e?.startTime || e?.startAt),
		endAt: formatDate(e?.endTime || e?.endAt),
		startMs: startMs ?? null,
		endMs: endMs ?? null,
		createdBy: String(e?.createdBy?._id ?? e?.createdBy ?? ''),
		enrolled: typeof enrolled === 'number' ? enrolled : 0,
		submissions: typeof submissions === 'number' ? submissions : 0,
		questions: Array.isArray(e?.questions) ? e.questions.map(q => String(q?._id ?? q)) : [],
		questionCount: e?.questionCount ?? (Array.isArray(e?.questions) ? e.questions.length : 0),
		evaluatedCount: e?.evaluatedCount ?? 0,
		publishedCount: e?.publishedCount ?? 0,
		createdAt: e?.createdAt ?? null,
		totalMarks: e?.totalMarks ?? 0,
		publishedAt: formatDate(e?.publishedAt),
		autoPublishResults: !!e?.autoPublishResults,
		aiPolicy: e?.aiPolicy ?? null,
		classroomId: e?.classroomId ? String(e.classroomId?._id ?? e.classroomId) : '',
		sourceMaterials: Array.isArray(e?.sourceMaterials) ? e.sourceMaterials.map(String) : [],
		generatedBy: e?.generatedBy ?? 'manual',
	};
};

const normalizeSubmission = s => {
	// Use the pre-calculated totalMarks from the backend if available
	const score = s?.totalMarks ?? s?.totalScore ?? s?.score ?? null;

	const maxScore =
		s?.maxScore ??
		(Array.isArray(s?.answers)
			? s.answers.reduce((acc, ans) => acc + (ans?.question?.max_marks || 0), 0)
			: (s?.totalMax ?? 0));

	return {
		id: String(s?._id ?? s?.id ?? ''),
		examId: String(s?.exam?._id ?? s?.exam ?? ''),
		examTitle: s?.exam?.title ?? s?.examTitle ?? 'Exam',
		studentId: String(s?.student?._id ?? s?.student ?? ''),
		studentName: s?.student?.fullname ?? s?.studentName ?? s?.student?.username ?? 'Student',
		status: String(s?.status ?? 'pending').toLowerCase(),
		score,
		maxScore,
		violations: Array.isArray(s.violations) ? s.violations : [],
		startedAt: s?.startedAt ? new Date(s.startedAt).toLocaleString() : '',
		submittedAt: s?.submittedAt ? new Date(s.submittedAt).toLocaleString() : '',
		evaluatedAt: s?.evaluatedAt ? new Date(s.evaluatedAt).toLocaleString() : '',
	};
};

export const normalizeIssue = i => ({
	id: String(i?._id ?? i?.id ?? ''),
	examId: String(i?.exam?._id ?? i?.exam ?? ''),
	examTitle: i?.exam?.title ?? i?.examTitle ?? 'Exam',
	issueType: i?.issueType ?? i?.type ?? 'General',
	description: i?.description ?? '',
	status: String(i?.status || 'open').toLowerCase(),
	reply: i?.reply ?? '',
	studentId: String(i?.student?._id ?? i?.student ?? ''),
	studentName: i?.student?.fullname ?? i?.studentName ?? 'Student',
	assignedToId: i?.assignedTo?._id ? String(i.assignedTo._id) : null,
	assignedTo: i?.assignedTo?.fullname ?? null,
	createdAt: i?.createdAt ? new Date(i.createdAt).toLocaleString() : (i?.created_at ?? ''),
	resolvedAt: i?.resolvedAt ? new Date(i.resolvedAt).toLocaleString() : (i?.resolved_at ?? ''),
	createdAtIso: i?.createdAt ?? i?.created_at ?? null,
	resolvedAtIso: i?.resolvedAt ?? i?.resolved_at ?? null,
	activityLog: Array.isArray(i.activityLog) ? i.activityLog : [],
	internalNotes: Array.isArray(i.internalNotes) ? i.internalNotes : [],
	submission: i.submission ? { id: String(i.submission?._id ?? i.submission) } : null,
});

const normalizeTeacher = t => {
	if (!t) return null;
	const addr = t?.address;
	let addressString = '';
	if (typeof addr === 'string' && addr.trim()) addressString = addr;
	else if (addr && typeof addr === 'object') {
		const parts = [addr.street, addr.city, addr.state, addr.postalCode, addr.country].filter(
			Boolean,
		);
		addressString = parts.join(', ');
	}
	return {
		id: String(t?._id ?? t?.id ?? t?.userId ?? ''),
		username: t?.username ?? '',
		fullname: t?.fullname ?? t?.name ?? '',
		email: t?.email ?? '',
		phonenumber: t?.phonenumber ?? t?.phone ?? '',
		department: t?.department ?? '',
		address: addressString,
		addressObj: addr && typeof addr === 'object' ? addr : null,
		createdAt: t?.createdAt ?? t?.created_at ?? null,
	};
};

// Normalizer for Question
const normalizeQuestion = q => ({
	id: String(q?._id ?? q?.id ?? ''),
	type: q?.type === 'multiple-choice' || q?.type === 'subjective' ? q.type : 'subjective',
	text: q?.text ?? '',
	remarks: q?.remarks ?? '',
	difficulty: q?.difficulty ?? 'medium',
	tags: Array.isArray(q?.tags) ? q.tags : [],
	max_marks: Number.isFinite(q?.max_marks) ? q.max_marks : 1,
	options: Array.isArray(q?.options)
		? q.options.map((o, i) => ({
				id: String(i),
				text: o?.text ?? '',
				isCorrect: !!o?.isCorrect,
			}))
		: [],
	answer: q?.answer ?? null,
	createdBy: String(q?.createdBy?._id ?? q?.createdBy ?? ''),
	sourceExam: String(q?.sourceExam ?? ''),
	createdAt: q?.createdAt || '',
	updatedAt: q?.updatedAt || '',
});

// Exams (Teacher)
export const createTeacherExam = async payload => {
	const res = await tryPost(EP.examCreate, payload);
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const addQuestionsToExam = async (examId, questionIds = []) => {
	const res = await tryPatch(EP.examAddQuestions(examId), { questionIds });
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const removeQuestionsFromExam = async (examId, questionIds = []) => {
	const res = await tryPatch(EP.examRemoveQuestions(examId), { questionIds });
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

// Set full question set (server validates ownership on draft)
export const setExamQuestions = async (examId, questionIds = []) => {
	const res = await tryPatch(EP.examSetQuestions(examId), { questionIds });
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const reorderExamQuestions = async (examId, order = []) => {
	const res = await tryPatch(EP.examReorder(examId), { order });
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const getTeacherExams = async (params = {}) => {
	// Prefer fast "my" exams list
	const res = await tryGet(EP.exams, { params });
	const payload = res?.data?.data ?? res?.data ?? { items: [] };
	const list = Array.isArray(payload?.items) ? payload.items : [];

	// Return the full paginated object with normalized items
	return {
		...payload,
		items: list.map(normalizeExam),
	};
};

export const getTeacherExamById = async examId => {
	const res = await safe(apiClient.get(EP.examById(examId)));
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const updateExam = async (examId, body = {}) => {
	const res = await tryPut(EP.examUpdate(examId), body);
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const endExamNow = async examId => {
	const res = await tryPost(EP.examEndNow(examId));
	return normalizeExam(res?.data?.data ?? res?.data ?? {});
};

export const cancelExam = async examId => {
	const res = await tryPost(EP.examCancel(examId));
	return normalizeExam(res?.data?.data ?? res?.data ?? {});
};

export const extendExamEnd = async (examId, payload) => {
	const res = await tryPatch(EP.examExtend(examId), payload);
	return normalizeExam(res?.data?.data ?? res?.data ?? {});
};

export const regenerateExamShareCode = async examId => {
	const res = await tryPost(EP.examRegenerateCode(examId));
	// The backend returns { searchId }, so we need to handle this partial update
	const data = res?.data?.data ?? res?.data ?? {};
	return { searchId: data.searchId };
};

// Keep for generic updates; for publishing prefer publishTeacherExam below
export const updateExamStatus = async (examId, statusBody = {}) => {
	return updateExam(examId, statusBody);
};

export const publishTeacherExam = async examId => {
	const res = await tryPost(EP.examPublish(examId), {});
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const duplicateTeacherExam = async examId => {
	const res = await tryPost(EP.examDuplicate(examId), {});
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeExam(data);
};

export const deleteExam = async examId => {
	const res = await tryDelete(EP.examDelete(examId));
	const ok = !!(
		res?.data?.success ??
		res?.data?.data?.success ??
		(res?.status >= 200 && res?.status < 300)
	);
	return { success: ok };
};

// Questions (Teacher)
export const getTeacherQuestions = async (params = {}) => {
	const res = await tryGet(EP.questions, { params });
	const payload = res?.data?.data ?? res?.data ?? { items: [] };
	// The backend returns a paginated object { items, page, limit }.
	// The component needs this full object.
	const list = Array.isArray(payload?.items) ? payload.items.map(normalizeQuestion) : [];
	return {
		...payload,
		items: list,
	};
};

export const createTeacherQuestion = async payload => {
	const res = await tryPost(EP.questionCreate, payload);
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeQuestion(data);
};

export const createQuestionsBulk = async items => {
	const res = await tryPost(EP.questionBulkCreate, { items });
	const data = res?.data?.data ?? res?.data ?? {};
	return { count: data.count || 0 };
};

// Optionals if needed later
export const updateTeacherQuestion = async (id, payload) => {
	const res = await tryPut(EP.questionUpdate(id), payload);
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeQuestion(data);
};

export const deleteTeacherQuestion = async id => {
	const res = await tryDelete(EP.questionDelete(id));
	const ok = !!(
		res?.data?.success ??
		res?.data?.data?.success ??
		(res?.status >= 200 && res?.status < 300)
	);
	return { success: ok };
};

// Submissions (Teacher)
export const getTeacherSubmissions = async examId => {
	const res = await tryGet(EP.submissionsByExam(examId));
	const list = res?.data?.data ?? res?.data ?? [];
	return Array.isArray(list) ? list.map(normalizeSubmission) : [];
};

export const evaluateTeacherSubmission = async submissionId => {
	// This endpoint seems unused, but correcting for consistency
	const res = await tryPost(`/api/v1/submissions/${submissionId}/evaluate-auto`);
	return res?.data?.data ?? res?.data ?? {};
};

export const updateSubmissionEvaluation = async (submissionId, evaluations) => {
	const res = await tryPut(EP.submissionEvalUpdate(submissionId), { evaluations });
	return res?.data?.data ?? res?.data ?? {};
};

export const getSubmissionForGrading = async submissionId => {
	const res = await tryGet(EP.submissionForGrading(submissionId));

	return res?.data?.data ?? res?.data ?? null;
};

export const publishSingleResult = async submissionId => {
	const res = await tryPost(EP.publishSingle(submissionId));
	return res?.data?.data ?? res?.data ?? {};
};

export const publishAllResults = async examId => {
	const res = await tryPost(EP.publishAll(examId));
	return res?.data?.data ?? res?.data ?? {};
};

// Issues (Teacher)
export const getTeacherIssues = async (params = {}) => {
	const res = await tryGet(EP.issues, { params });

	const list = res?.data?.data || [];
	return Array.isArray(list) ? list.map(normalizeIssue) : [];
};

export const getTeacherIssueById = async issueId => {
	const res = await tryGet(EP.issueById(issueId));
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeIssue(data);
};

export const resolveTeacherIssue = async (issueId, reply) => {
	const res = await tryPatch(EP.issueResolve(issueId), { reply });
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeIssue(data);
};

export const updateTeacherIssueStatus = async (issueId, status) => {
	const res = await tryPatch(EP.issueStatus(issueId), { status });
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeIssue(data);
};

// Service function to add an internal note
export const addInternalNote = async (issueId, note) => {
	const res = await tryPost(EP.issueAddNote(issueId), { note });

	return res?.data?.data;
};

// Service function to resolve issues in bulk
export const bulkResolveIssues = async (issueIds, reply) => {
	const res = await tryPost(EP.issueBulkResolve, { issueIds, reply });

	return res?.data?.data ?? { updatedCount: 0 };
};

// Profile & Settings (Teacher)
export const updateTeacherProfile = async profile => {
	// Allow partial updates by passing the profile object directly.
	// The backend handles undefined fields by ignoring them (Mongoose behavior).
	const res = await tryPut(EP.teacherUpdate, profile);
	const data = res?.data?.data ?? res?.data ?? {};
	return normalizeTeacher(data);
};

export const changeTeacherPassword = async ({ currentPassword, newPassword }) => {
	const res = await tryPut(EP.teacherChangePassword, { currentPassword, newPassword });
	const data = res?.data?.data ?? res?.data ?? { success: true };
	return { success: !!(data?.success ?? true) };
};

// Dashboard (Teacher)
export const getTeacherDashboardStats = async () => {
	const res = await tryGet(EP.teacherDashboardStats);

	// server returns ApiResponse.success -> { success: true, data: {...} }
	const payload = res?.data?.data ?? res?.data ?? res;

	// Defensive extraction supporting multiple server shapes
	const examsPayload = payload?.exams ?? payload?.examStats ?? {};
	const submissionsPayload = payload?.submissions ?? payload?.submissionStats ?? {};
	const issuesPayload = payload?.issues ?? {};

	const examsToReview = Array.isArray(payload?.examsToReview) ? payload.examsToReview : [];
	const recentSubmissions = Array.isArray(payload?.recentSubmissions)
		? payload.recentSubmissions
		: [];

	// Normalize teacher info if present (server may return teacher object)
	const teacherPayload = payload?.teacher ?? payload?.teacherInfo ?? payload?.teacherData ?? {};
	const teacher =
		typeof normalizeTeacher === 'function' ? normalizeTeacher(teacherPayload) : teacherPayload;

	return {
		exams: {
			total: Number(examsPayload?.total ?? examsPayload?.totalExams ?? 0),
			live: Number(examsPayload?.live ?? 0),
			scheduled: Number(examsPayload?.scheduled ?? 0),
			draft: Number(examsPayload?.draft ?? 0),
			totalEnrolled: Number(examsPayload?.totalEnrolled ?? 0),
		},
		issues: {
			open: Number(issuesPayload?.open ?? 0),
		},
		submissions: {
			pending: Number(submissionsPayload?.pending ?? payload?.pending ?? 0),
		},
		examsToReview,
		recentSubmissions,
		analytics: payload?.analytics ?? { scoreDistribution: [], examPerformance: [] },
		teacher,
	};
};

// Classrooms (Teacher)
export const getTeacherClassrooms = async () => {
	const res = await tryGet(EP.classrooms);
	return res?.data?.data || [];
};

export const createTeacherClassroom = async payload => {
	const res = await tryPost(EP.classroomCreate, payload);
	return res?.data?.data || {};
};

export const getTeacherClassroomById = async id => {
	const res = await tryGet(EP.classroomById(id));
	return res?.data?.data || null;
};

export const deleteTeacherClassroom = async id => {
	const res = await apiClient.delete(EP.classroomDelete(id));
	return res?.data;
};

export const resetClassroomJoinCode = async id => {
	const res = await apiClient.put(EP.classroomResetJoinCode(id));
	return res?.data?.data || null;
};

export const uploadClassroomMaterial = async (classroomId, formData) => {
	const res = await apiClient.post(EP.classroomUploadMaterial(classroomId), formData, {
		headers: { 'Content-Type': 'multipart/form-data' },
	});
	return res?.data?.data || null;
};

export const deleteClassroomMaterial = async (classroomId, materialId) => {
	const res = await apiClient.delete(EP.classroomDeleteMaterial(classroomId, materialId));
	return res?.data;
};

export const approveClassroomStudent = async (classroomId, studentId) => {
	const res = await apiClient.post(EP.classroomApprove(classroomId, studentId));
	return res?.data;
};

export const rejectClassroomStudent = async (classroomId, studentId) => {
	const res = await apiClient.post(EP.classroomReject(classroomId, studentId));
	return res?.data;
};

export const getMaterialDownloadUrl = async (classroomId, materialId) => {
	const res = await apiClient.get(`/api/v1/classrooms/${classroomId}/materials/${materialId}/download`);
	return res?.data?.data?.downloadUrl || res?.data?.data?.url || null;
};

export const reEmbedClassroomMaterial = async (classroomId, materialId) => {
	const res = await apiClient.post(
		`/api/v1/classrooms/${classroomId}/materials/${materialId}/re-embed`,
		{},
		{ timeout: 120000 },
	);
	return res?.data?.data || res?.data || {};
};

// Export
export const exportTeacherProfileCsv = () =>
	apiClient.get('/api/v1/teachers/export/profile', { responseType: 'blob' });
export const exportTeacherExamsCsv = () =>
	apiClient.get('/api/v1/teachers/export/exams', { responseType: 'blob' });
export const exportExamSubmissionsCsv = examId =>
	apiClient.get(`/api/v1/submissions/exam/${examId}/export`, { responseType: 'blob' });

// Service function to get exam statistics
export const getExamStats = async () => {
	const res = await apiClient.get('/api/v1/exams/stats');
	return res?.data?.data ?? {};
};
